#!/usr/bin/env python3
"""neo_update — install, update and roll back a packaged Neo instance.

Runs as ROOT (neo-updater.service, from neo-updater.timer / neo-updater.path)
with the system python3 + apt's python3-cryptography. Stdlib only otherwise:
the updater must keep working when the release it is replacing is broken.

Layout (argument > environment > what the install recorded):
    NEO_ROOT  the release prefix: releases/<ver>, current -> releases/<ver>,
              venvs/, bin/ (default: this file's own prefix when it runs as
              <prefix>/bin/neo_update.py or from inside a release)
    NEO_DATA  DBs, workspaces, update-status.json, www/
              (default: NEO_DATA in <prefix>/current/.neo-layout)
    NEO_ETC   neo.env, publisher.pub (default: the directory of NEO_ENV_FILE
              in <prefix>/current/.neo-layout)
The installer (neo/install/install.sh) passes all three. Every release gets a
fresh .neo-layout, and the unit TEMPLATES under neo/install/units/ are
re-rendered from the new release on every update.

One update, in order (every step after "snapshot" is covered by rollback):

    check feed -> download -> verify signature (pinned key) -> unpack to
    releases/<ver> -> [allow_neo_mods: replay local mods; conflict = PAUSE]
    -> .neo-layout + venvs -> drain (wait for in-flight turns) -> stop units ->
    snapshot DBs (sqlite backup API) -> migrations -> flip symlink -> render
    units + publish the SPA -> start units -> /healthz + smoke -> done.

    ANY failure after the snapshot: stop units, flip back, restore the
    snapshot, start, confirm healthy, record the failure.

The order differs from "snapshot, migrate, drain, flip" on purpose: services
are STOPPED before the snapshot so the snapshot is consistent and a restore
never races a live writer. Downtime is seconds (one box, SQLite).

CLI:
    neo_update.py --status
    neo_update.py --check                 # feed only; records available_version
    neo_update.py --auto                  # timer: honours update_mode/channel/window
    neo_update.py --install-now           # button: ignores mode/window; non-root -> request file
    neo_update.py --os-security-now       # button: install pending Ubuntu security updates now
    neo_update.py --os-lane               # neo-os-lane.path (git-checkout servers): os-security | reboot
    neo_update.py --artifact T --sig S    # install a local artifact (installer, tests, offline)
    neo_update.py --first-install --artifact T --sig S
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as _dt
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

KEEP_RELEASES = 3
KEEP_SNAPSHOTS = 3
PROC = Path("/proc")
HISTORY_MAX = 25
UNITS = ("neo-web", "neo-sessions")          # web first, like neo_promote
# Long-running optional services: restarted with the core when installed
# (install.sh renders a unit only when its group was selected), never
# health-gated. Timers' oneshot services pick up the new code by themselves.
OPTIONAL_SERVICES = ("neo-slack", "neo-email-send", "neo-email-watchdog",
                     "neo-voice", "neo-usage-report")


def _env_number(name: str, default: int, kind: Callable = int) -> Any:
    """A setting from neo.env. One that is no sensible number must not keep the
    updater and the recovery from starting: the default holds instead."""
    try:
        v = kind(os.environ.get(name) or default)
        return v if 0 <= v <= 10 ** 7 else default
    except (ValueError, OverflowError):
        return default


SYSTEMD_DIR = Path(os.environ.get("NEO_SYSTEMD_DIR") or "/etc/systemd/system")
HEALTH_URL = os.environ.get("NEO_HEALTH_URL", "http://127.0.0.1:8443/healthz")
SPA_URL = os.environ.get("NEO_SPA_URL", "http://127.0.0.1/app/")
HEALTH_TIMEOUT = _env_number("NEO_HEALTH_TIMEOUT", 150) or 150    # 0: every update would be undone
DRAIN_SECS = _env_number("NEO_UPDATE_DRAIN_SECS", 300)
# Mutable dirs a release keeps INSIDE the code tree become symlinks into the
# data dir (release-relative -> data-relative). Every runtime path now lives
# under NEO_DATA by construction (neo.core.paths), so the table is empty; it
# stays as the one place to add such a link should a release need one.
DATA_LINKS: dict[str, str] = {}
# Release-relative env files linked to the one instance env. None: the code
# reads NEO_ENV_FILE (neo.core.paths.env_file).
ENV_LINKS: tuple[str, ...] = ()
VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$")

# -- local changes (allow_neo_mods) ------------------------------------------
# An instance's own code changes run as releases/<X>+local.<N>: a copy of the
# signed release X plus the files the change touches. The signed release stays
# on disk untouched and <prefix>/vendor points at it. ROOT ONLY EVER RUNS
# VENDOR CODE: units, this updater and every root script come from there, so a
# local change can alter what Neo does as its own user and nothing more.
#
# What a local change may never touch: files root executes or trusts, and the
# release's own identity. tools/neo_localmods.py carries the same tuple, to
# refuse early; this is the copy that decides.
PROTECTED = ("neo/install/", "deploy/", "MANIFEST.json", ".neo-layout", ".git",
             "requirements.txt", "requirements-lock.txt",
             "neo/channels/voice/requirements.txt",
             "neo/channels/voice/requirements-lock.txt",
             "neo/web/static/desktop/downloads.json")
# Root runs or installs these (the stored-app launcher and its installer, the script
# that makes the turn accounts, the web standby installer), so a local change
# may not add, edit or remove them: names that start like this are protected too.
PROTECTED_STARTS = ("tools/app_launcher_", "tools/turn_users_provision.sh",
                    "tools/turn_stop_root.py", "tools/install_web_standby.sh", "tools/nginx/",
                    "tools/managed_settings_install.py", "tools/turn_firewall.py")
MIN_FREE_BYTES = 256 * 1024 * 1024  # a package never takes the disk below this: Neo is still running
LOCAL_MAX_BYTES = 512 * 1024 * 1024
LOCAL_MAX_FILES = 20000
LOCAL_LOCK_WAIT_SECS = _env_number("NEO_LOCAL_LOCK_WAIT_SECS", 1800)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def protected_paths(paths, extra: tuple = ()) -> list[str]:
    """The PATHS a local change may not touch."""
    bad = []
    for p in paths:
        parts = p.split("/")
        if any(p.startswith(x) if x.endswith("/") else (p == x or p.startswith(x + "/"))
               for x in PROTECTED + tuple(extra)) or p.startswith(PROTECTED_STARTS) \
                or ".venv" in parts or ".git" in parts:
            bad.append(p)
    return bad


def read_plain(path: Path, cap: int = 16 << 20, raw: bool = False) -> Any:
    """Read a file the service user could replace: never through a link, which
    could point root at a file that user may not read. Text, or bytes when RAW."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with open(fd, "rb") if raw else open(fd, encoding="utf-8", errors="replace") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path} is not a plain file")
        return f.read(cap)


def too_deep(v: Any, left: int = 32) -> bool:
    """Nested so far that writing it again can fail."""
    if not isinstance(v, (dict, list)):
        return False
    return left == 0 or any(too_deep(x, left - 1) for x in (v.values() if isinstance(v, dict) else v))


def write_in_data(path: Path, text: str, mode: int = 0o644) -> None:
    """Replace PATH, a file in a folder the service user owns. The temp file is
    always new and is changed through its descriptor, so a link planted there
    is never written through."""
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fchmod(f.fileno(), mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def bare_env() -> dict:
    """What a program that root starts as Neo's account inherits. Root's own session may
    hold keys and tokens, and that account can read them from the program."""
    if os.geteuid() != 0:
        return dict(os.environ)
    keep = ("TZ", "LANG", "LANGUAGE", "NEO_ROOT", "NEO_DATA", "NEO_ETC", "NEO_USER")
    return {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            **{k: v for k, v in os.environ.items() if k in keep or k.startswith("LC_")}}


class UpdateError(RuntimeError):
    """A step failed; the message is what the status file and UI show.

    ``kind`` names the case for user_message(): bad-signature, no-key,
    already-running, in-use, downgrade, min-upgrade, unsigned-pointer, unreadable,
    no-space, damaged-backup, half-restored, unhealthy (Neo is not back on any version)."""

    def __init__(self, msg: str = "", kind: Optional[str] = None):
        super().__init__(msg)
        self.kind = kind


class Paused(RuntimeError):
    """Local mods conflict: stay on the current version, ask the admin."""


class Busy(UpdateError):
    """Another updater holds the lock: leave ITS progress record alone."""


# ---------------------------------------------------------------------------
# layout
# ---------------------------------------------------------------------------

def _self_prefix() -> Optional[Path]:
    """The prefix this file belongs to: <prefix>/bin/neo_update.py or
    <prefix>/releases/<ver>/neo/install/neo_update.py."""
    here = Path(__file__).resolve()
    if here.parent.name == "bin":
        return here.parent.parent
    if len(here.parents) > 4 and here.parents[3].name == "releases":
        return here.parents[4]
    return None


def read_layout_file(path: Path) -> dict:
    """KEY=VALUE pairs of a .neo-layout ({} when absent)."""
    out = {}
    try:
        for line in path.read_text().split("\n"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


class Layout:
    def __init__(self, root: Optional[str] = None, data: Optional[str] = None,
                 etc: Optional[str] = None):
        r = root or os.environ.get("NEO_ROOT") or os.environ.get("NEO_PREFIX")
        if not r and os.environ.get("NEO_HOME"):
            r = str(Path(os.environ["NEO_HOME"]).parent)  # NEO_HOME is <prefix>/current
        rp = Path(r) if r else _self_prefix()
        if rp is None:
            raise UpdateError("cannot tell where Neo is installed: set NEO_ROOT "
                              "(the release prefix) or run <prefix>/bin/neo_update.py")
        self.root = rp
        rec = read_layout_file(rp / "current" / ".neo-layout")
        d = data or os.environ.get("NEO_DATA") or rec.get("NEO_DATA")
        e = etc or os.environ.get("NEO_ETC") or (
            str(Path(rec["NEO_ENV_FILE"]).parent) if rec.get("NEO_ENV_FILE") else None)
        if not d or not e:
            raise UpdateError("cannot tell the data/config dirs: set NEO_DATA and NEO_ETC "
                              f"(or install a release with {rp / 'current' / '.neo-layout'})")
        self.data = Path(d)
        self.etc = Path(e)
        self.feed_names: dict[str, Any] = {}  # build number -> name in the signed feed record

    releases = property(lambda s: s.root / "releases")
    current = property(lambda s: s.root / "current")
    vendor = property(lambda s: s.root / "vendor")
    venvs = property(lambda s: s.root / "venvs")
    # In the root-owned prefix too: the service user owns the data dir, so it
    # could swap a folder there while root writes in it or reads it back.
    downloads = property(lambda s: s.root / "downloads")
    snapshots = property(lambda s: s.root / "snapshots")
    old_snapshots = property(lambda s: s.data / "snapshots")  # until 2026-12
    bin = property(lambda s: s.root / "bin")
    status_file = property(lambda s: s.data / "update-status.json")
    request_file = property(lambda s: s.data / "update-request.json")
    # Also there: the service user could hold a lock in the data dir for ever, or put a folder in its place.
    lock_file = property(lambda s: s.root / "update.lock")
    # In the root-owned prefix, never the data dir: recovery points `current` at
    # paths this file names, so the service user must not be able to write it.
    journal_file = property(lambda s: s.root / "update-journal.json")
    held_file = property(lambda s: s.root / "held-release.json")
    pubkey = property(lambda s: s.etc / "publisher.pub")
    env_file = property(lambda s: s.etc / "neo.env")

    @property
    def web_root(self) -> Path:
        """Where nginx serves the SPA from: NEO_WEB_ROOT in neo.env, else
        <data>/www (the same rule as neo.core.paths.web_root)."""
        v = read_env_file(self.env_file).get("NEO_WEB_ROOT")
        return Path(v) if v else self.data / "www"

    @property
    def state_db(self) -> Path:
        """The instance's state DB: neo.env decides, never the caller's env
        (the updater runs from a timer, the button and a terminal alike)."""
        v = read_env_file(self.env_file).get("NEO_STATE_DB")
        return Path(v) if v else self.data / "state.db"

    def current_release(self) -> Optional[Path]:
        try:
            return self.current.resolve(strict=True) if self.current.is_symlink() else None
        except OSError:
            return None

    def base_release(self, release: Path) -> Path:
        """The signed release RELEASE was built from (itself, unless it
        carries local changes)."""
        base = ((read_manifest(release) or {}).get("local") or {}).get("base")
        if not base:
            return release
        if not VERSION_RE.match(str(base)) or "+" in str(base):
            raise UpdateError(f"bad base version {base!r} in {release.name}")
        return self.releases / str(base)

    def held_release(self) -> Optional[Path]:
        """The verified release waiting for a combined version, if any."""
        try:
            ver = str(json.loads(self.held_file.read_text())["version"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if not VERSION_RE.match(ver) or "+" in ver:
            return None
        p = self.releases / ver
        man = None if p.is_symlink() else read_manifest(p)
        return p if man and man.get("version") == ver and not man.get("local") else None

    def vendor_release(self) -> Optional[Path]:
        """The signed release root may run code from."""
        cur = self.current_release()
        return self.base_release(cur) if cur else None

    def shown(self, version: Any) -> str:
        return shown_version(version, _release_name(self, version))

    def current_version(self) -> Optional[str]:
        rel = self.current_release()
        if not rel:
            return None
        m = read_manifest(rel)
        return (m or {}).get("version") or rel.name


def _release_name(layout: Layout, ver: Any, seen: Any = None) -> Optional[str]:
    """The name of release VER: its own signed manifest, else what the signed feed
    said in this run, else SEEN (what the status file already showed)."""
    if not isinstance(ver, str) or not VERSION_RE.match(ver):
        return None
    man = read_manifest(layout.releases / ver)
    names = seen if isinstance(seen, dict) else {}
    return (clean_release_name(man.get("release_name")) if isinstance(man, dict) else None) \
        or clean_release_name(layout.feed_names.get(ver)) or clean_release_name(names.get(ver))


def read_manifest(release_dir: Path) -> Optional[dict]:
    try:
        return json.loads((release_dir / "MANIFEST.json").read_text())
    except (OSError, ValueError):
        return None


def clean_release_name(v: Any) -> Optional[str]:
    """The public name of a release ("3.7"), or None. It comes from a package or a
    feed and is only ever shown: no comparison and no decision may use it."""
    return v if isinstance(v, str) and re.fullmatch(r"[0-9]{1,3}(\.[0-9]{1,3}){1,3}", v) else None


def shown_version(version: Optional[str], name: Any = None) -> str:
    """What a person reads: "Neo 3.7 (build 2026.12.28.1)", or the bare build
    number of a release that carries no name."""
    n = clean_release_name(name)
    return f"Neo {n} (build {version})" if n and version else str(version or "")


def read_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        for line in path.read_text().split("\n"):   # as systemd: a form feed inside a value ends no line
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def version_key(v: str) -> tuple:
    """YYYY.MM.DD.N (+local.M) compares numerically; anything else lexically."""
    base, _, local = (v or "").partition("+")

    def key(v: str) -> tuple:
        return tuple((0, int(p), "") if p.isdigit() else (1, 0, p)
                     for p in re.split(r"[.\-]", v))
    return (key(base), key(local) if local else ())


def now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(v: Any) -> Optional[float]:
    """ISO-8601 'Z' string or epoch number -> epoch seconds (None if unreadable)."""
    try:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v) if math.isfinite(v) else None
        if not isinstance(v, str) or not v:
            return None
        d = _dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=_dt.timezone.utc)
        return d.timestamp()
    except (ValueError, OverflowError):
        return None


def one_line(msg: Optional[str], limit: int = 200) -> Optional[str]:
    if not msg:
        return None
    line = str(msg).strip().splitlines()[0] if str(msg).strip() else ""
    return (line[: limit - 1] + "…") if len(line) > limit else line


# The install steps, in order, with the plain label Settings > Updates shows.
# Keys that are also ``state`` values keep their old meaning.
INSTALL_STEPS = (
    ("checking", "Checking for updates"),
    ("downloading", "Downloading"),
    ("verifying", "Checking signature"),
    ("unpacking", "Unpacking"),
    ("localmods", "Re-applying local changes"),
    ("venvs", "Preparing Python packages"),
    ("draining", "Waiting for running tasks"),
    ("stopping", "Stopping Neo"),
    ("snapshot", "Backing up data"),
    ("migrating", "Updating the database"),
    ("flipping", "Switching to {version}"),
    ("restarting", "Starting Neo"),
    ("health", "Health check"),
)
INSTALL_STEP_LABELS = dict(INSTALL_STEPS)
# A progress record left "active" by an updater that died is ignored after this.
PROGRESS_STALE_SECS = _env_number("NEO_PROGRESS_STALE_SECS", 7200)


def step_label(key: str, version: Optional[str] = None) -> str:
    lab = INSTALL_STEP_LABELS.get(key, key)
    return lab.replace("{version}", version or "the new version")


def data_text(left: Any) -> str:
    if left == "partly":
        return "the backup of your data could only be put back in part; a person needs to look at your data"
    return ("the backup of your data could not be put back, so your data was left as it is"
            if left else "your data was restored")


def still_running(cur: Any, shown: Callable = str) -> str:
    named = shown(cur)
    return f"Neo is still running {cur}." if named == cur else f"Still running {named}."


def user_message(res: Optional[dict] = None, err: Optional[BaseException] = None,
                 current: Optional[str] = None, shown: Callable = str) -> str:
    """The sentence a person sees for an update outcome (one place, so the
    terminal, the status file and Settings > Updates all say the same thing).
    Plain words: what happened, what is running now, whether anything changed."""
    cur = current or (res or {}).get("running") or (res or {}).get("current") \
        or (res or {}).get("previous")
    named = shown(cur) if cur else ""
    run = " " + still_running(cur, shown) if cur else ""
    if getattr(err, "kind", None) == "unhealthy" or (res or {}).get("unhealthy"):
        return ("The update did not finish and Neo did not come back healthy: "
                f"{one_line(str(err or res.get('error')), 600)}. A person needs to look at this server.")
    data = data_text((res or {}).get("data_left"))
    if err is not None:
        kind = getattr(err, "kind", None)
        if isinstance(err, Paused):
            return f"Update paused: {err}. Nothing was changed.{run}"
        if kind == "bad-signature":
            return ("This package was not signed by the key this Neo trusts, so it was "
                    f"refused. Nothing was changed.{run}")
        if kind == "no-key":
            return ("This Neo has no trusted release key installed, so it cannot check "
                    "a package. Nothing was changed.")
        if kind == "already-running":
            return f"That version is already installed. Nothing to do.{run}"
        if kind == "half-restored":
            return f"{one_line(str(err), 500)}. Nothing was changed."
        if kind == "in-use":
            return f"{one_line(str(err), 300)}. Nothing was changed. Try again when that work has finished.{run}"
        if kind == "downgrade":
            return f"That package is older than the running version, so it was refused. Nothing was changed.{run}"
        if kind == "min-upgrade":
            return f"{err}. Install the intermediate release first. Nothing was changed.{run}"
        if kind == "no-space":
            return f"{one_line(str(err), 300)}. Nothing was changed. Free some space and try again.{run}"
        if kind == "unsigned-pointer":
            return f"The update feed was not signed, so it was ignored. Nothing was changed.{run}"
        return f"The update did not finish: {one_line(str(err), 160)}.{run}"
    r = res or {}
    skipped = (" These databases were not backed up, and need a look: "
               f"{one_line('; '.join(r['not_backed_up']), 300)}." if r.get("not_backed_up") else "")
    if r.get("action") == "no-feed":
        return ("No update feed is set up, so there is nothing to check. Install a signed "
                "package directly with neo_update.py --artifact.")
    if r.get("action") == "up-to-date":
        return f"Neo is up to date{f' ({named})' if cur else ''}."
    if r.get("action") == "recovered":
        return r.get("message") or "An interrupted update was cleaned up."
    if r.get("action") == "checked":
        if r.get("available") and shown(r["available"]) != r["available"]:
            return f"{shown(r['available'])} is available."
        return (f"Version {r['available']} is available." if r.get("available")
                else f"No newer version was found.{run}")
    if r.get("action") == "outside-window":
        return f"Automatic updates wait for the update window ({r.get('window')}).{run}"
    if r.get("action") == "apply-local":
        if r.get("ok"):
            return f"The change is live as {shown(r.get('version'))}. Neo is healthy.{skipped}"
        if r.get("rolled_back"):
            return (f"The change failed its health check ({one_line(r.get('error'), 120)}). Neo went "
                    f"back to {shown(r.get('running'))} and {data}.{r.get('pages') or ''}")
        return f"The change was not installed: {one_line(r.get('error'), 160)}.{run}"
    if r.get("ok"):
        return f"Updated to {shown(r.get('version'))}. Neo is healthy.{skipped}"
    if r.get("rolled_back"):
        return (f"The update to {shown(r.get('version'))} failed its health check "
                f"({one_line(r.get('error'), 120)}). Neo went back to {shown(r.get('running'))} "
                f"and {data}.{r.get('pages') or ''}")
    return f"The update did not finish: {one_line(r.get('error'), 160)}.{run}"


# ---------------------------------------------------------------------------
# status file (C's Settings > Updates reads this)
# ---------------------------------------------------------------------------

class Status:
    def __init__(self, layout: Layout):
        self.layout = layout
        self.wrote = True  # whether the last write reached the disk

    def read(self) -> dict:
        """Neo's account can put anything here. What has another form than this
        class writes is dropped, so it cannot stop an update."""
        try:
            st = json.loads(read_plain(self.layout.status_file))
        except (OSError, ValueError, RecursionError):
            return {}
        if not isinstance(st, dict) or too_deep(st):
            return {}
        if "history" in st:
            h = st["history"]
            st["history"] = [e for e in h if isinstance(e, dict)] if isinstance(h, list) else []
        p = st.get("progress")
        if p is not None and not (isinstance(p, dict) and isinstance(p.get("steps", []), list)
                                  and isinstance(p.get("to_version") or "", str)):
            del st["progress"]
        return st

    def write(self, **fields: Any) -> dict:
        st = self.read()
        st.update(fields)
        st.setdefault("history", [])
        st["current_version"] = self.layout.current_version()
        st["release_names"] = self._names(st)
        st["updated_at"] = now_iso()
        p = self.layout.status_file
        p.parent.mkdir(parents=True, exist_ok=True)
        # The web app (user neo) reads this; it holds no secrets.
        try:
            write_in_data(p, json.dumps(st, indent=2, sort_keys=True))
            self.wrote = True
        except OSError as e:  # only a report: a full disk here must not stop an update half way
            self.wrote = False
            print(f"the update status was not written: {e}", file=sys.stderr)
        return st

    def _names(self, st: dict) -> dict:
        """Build number -> public name, for every version this record mentions."""
        rows = [e for e in (*st["history"], st.get("last_result"), st.get("progress"),
                            {"version": st["current_version"]},
                            {"version": st.get("available_version")}) if isinstance(e, dict)]
        vers = {e.get(k) for e in rows for k in ("version", "from_version", "to_version", "rolled_back_to")
                if isinstance(e.get(k), str)}
        named = ((v, _release_name(self.layout, v, st.get("release_names"))) for v in sorted(vers))
        return {v: n for v, n in named if n}

    def state(self, state: str, **extra: Any) -> None:
        prog = self._advance(state)
        if prog is not None:
            extra["progress"] = prog
        self.write(state=state, **extra)

    # -- install progress (Settings > Updates stepper) ----------
    # Additive: ``progress`` is a new key; ``state`` keeps its old values, so
    # a reader that only knows ``state`` keeps working.

    def _progress(self) -> dict:
        p = self.read().get("progress")
        return p if isinstance(p, dict) else {}

    def install_active(self) -> bool:
        p = self._progress()
        if not p.get("active"):
            return False
        started = _epoch(p.get("started_at"))
        # -300: a clock set back a little. Later than that is no start of ours.
        return started is not None and -300 < time.time() - started < PROGRESS_STALE_SECS

    def begin_install(self, *, from_version: Optional[str], to_version: Optional[str] = None,
                      with_mods: bool = False, started_at: Optional[str] = None,
                      by: str = "") -> dict:
        """Open a progress record for one install. A second updater that
        loses the lock must not reset the first one's clock, so an active,
        fresh record is kept (only the target version is filled in)."""
        if self.install_active():
            p = self._progress()
            if to_version and not p.get("to_version"):
                p["to_version"] = to_version
                self.write(progress=p)
            return p
        steps = [k for k, _ in INSTALL_STEPS if with_mods or k != "localmods"]
        p = {"active": True, "started_at": started_at or now_iso(),
             "from_version": from_version, "to_version": to_version, "by": by or None,
             "steps": steps, "total": len(steps), "step": None, "label": None,
             "index": 0, "step_started_at": None}
        self.write(progress=p)
        return p

    def _advance(self, state: str) -> Optional[dict]:
        """The progress record moved to ``state`` (None when no install is
        being tracked or ``state`` is not an install step)."""
        if state not in INSTALL_STEP_LABELS or not self.install_active():
            return None
        p = self._progress()
        steps = p.get("steps") or [k for k, _ in INSTALL_STEPS]
        if state not in steps:  # e.g. localmods turned on mid-run
            steps = [k for k, _ in INSTALL_STEPS if k in steps or k == state]
            p["steps"], p["total"] = steps, len(steps)
        p.update(step=state, label=step_label(state, self.layout.shown(p.get("to_version"))),
                 index=steps.index(state) + 1, step_started_at=now_iso())
        return p

    def step(self, key: str) -> None:
        """Record a progress step that has no ``state`` of its own (the DB
        snapshot happens while ``state`` still says stopping)."""
        p = self._advance(key)
        if p is not None:
            self.write(progress=p)

    def end_install(self, result: str, *, to_version: Optional[str] = None,
                    error: Optional[str] = None, rolled_back_to: Optional[str] = None) -> None:
        """Close the progress record: result success | rolled_back | failed |
        paused, with the time it took and, on failure, which step broke."""
        p = self._progress()
        if not p.get("active"):
            return
        fin = now_iso()
        started = _epoch(p.get("started_at"))
        p.update(active=False, result=result, ok=result == "success", finished_at=fin,
                 duration_s=(max(0, int(round(time.time() - started)))
                             if started is not None else None))
        if to_version:
            p["to_version"] = to_version
        if result != "success":
            p["failed_step"] = p.get("step")
            p["failed_label"] = p.get("label")
            p["reason"] = one_line(error, 400)   # may end in the command to run
            if rolled_back_to:
                p["rolled_back_to"] = rolled_back_to
        self.write(progress=p)

    def record(self, version: str, result: str, *, rolled_back: bool = False,
               error: Optional[str] = None, ok: Optional[bool] = None) -> dict:
        st = self.read()
        hist = list(st.get("history") or [])
        entry = {"version": version, "at": now_iso(), "result": result,
                 "rolled_back": rolled_back, "error": error}
        hist.insert(0, entry)
        last = {"ok": (result == "success") if ok is None else ok,
                "version": version, "at": entry["at"], "error": error,
                "result": result, "rolled_back": rolled_back}
        return self.write(history=hist[:HISTORY_MAX], last_result=last)


# ---------------------------------------------------------------------------
# signatures: ed25519 over sha256(tarball)  (contract: A builds, B verifies)
# ---------------------------------------------------------------------------

_ED25519_SPKI_PREFIX = bytes.fromhex("302a300506032b6570032100")


def _load_pubkey_bytes(path: Path) -> bytes:
    """Raw 32-byte ed25519 public key from PEM, base64 or raw file."""
    data = path.read_bytes()
    text = data.strip()
    if b"BEGIN PUBLIC KEY" in text:
        b64 = b"".join(l for l in text.splitlines() if l and not l.startswith(b"-----"))
        der = base64.b64decode(b64)
        if not der.startswith(_ED25519_SPKI_PREFIX) or len(der) != 44:
            raise UpdateError(f"{path}: not an ed25519 public key")
        return der[-32:]
    if len(data) == 32:
        return data
    try:
        raw = base64.b64decode(text, validate=True)
    except ValueError:
        raw = b""
    if len(raw) == 32:
        return raw
    if len(raw) == 44 and raw.startswith(_ED25519_SPKI_PREFIX):
        return raw[-32:]
    try:
        raw = bytes.fromhex(text.decode())
        if len(raw) == 32:
            return raw
    except ValueError:
        pass
    raise UpdateError(f"{path}: unrecognised public key format")


def _load_sig_bytes(sig: bytes) -> bytes:
    if len(sig) == 64:
        return sig
    t = sig.strip()
    with contextlib.suppress(ValueError):
        raw = base64.b64decode(t, validate=True)
        if len(raw) == 64:
            return raw
    with contextlib.suppress(ValueError):
        raw = bytes.fromhex(t.decode())
        if len(raw) == 64:
            return raw
    raise UpdateError("signature is not 64 bytes (raw, base64 or hex)")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_digest_sig(digest: bytes, sig: bytes, pubkey: Path) -> None:
    """Raise UpdateError unless ``sig`` is the publisher's ed25519 signature
    over ``digest``. cryptography when importable, else openssl."""
    pk = _load_pubkey_bytes(pubkey)
    sigb = _load_sig_bytes(sig)
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        return _verify_openssl(digest, sigb, pk)
    try:
        Ed25519PublicKey.from_public_bytes(pk).verify(sigb, digest)
    except InvalidSignature:
        raise UpdateError("This update was not signed by the publisher this Neo trusts, so Neo did not install it "
                          "(signature verification FAILED against the pinned publisher key)",
                          kind="bad-signature")


def _verify_openssl(digest: bytes, sig: bytes, pk: bytes) -> None:
    with tempfile.TemporaryDirectory() as d:
        dp = Path(d)
        pem = (b"-----BEGIN PUBLIC KEY-----\n"
               + base64.b64encode(_ED25519_SPKI_PREFIX + pk) + b"\n-----END PUBLIC KEY-----\n")
        (dp / "pub.pem").write_bytes(pem)
        (dp / "msg").write_bytes(digest)
        (dp / "sig").write_bytes(sig)
        r = subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey",
                            str(dp / "pub.pem"), "-rawin", "-in", str(dp / "msg"),
                            "-sigfile", str(dp / "sig")], capture_output=True)
        if r.returncode != 0:
            raise UpdateError("This update was not signed by the publisher this Neo trusts, so Neo did not install it "
                          "(signature verification FAILED against the pinned publisher key)",
                          kind="bad-signature")


def _mismatch(want: str, got: str) -> str:
    return ("The download did not match what the publisher signed, so Neo did not install it "
            f"(sha256 mismatch: feed says {want[:16]}…, got {got[:16]}…)")


def verify_artifact(tarball: Path, sig_path: Path, pubkey: Path,
                    expect_sha256: Optional[str] = None) -> str:
    if not pubkey.is_file():
        raise UpdateError(f"no pinned publisher key at {pubkey}", kind="no-key")
    digest_hex = sha256_file(tarball)
    if expect_sha256 and expect_sha256.lower() != digest_hex:
        raise UpdateError(_mismatch(expect_sha256, digest_hex))
    verify_digest_sig(bytes.fromhex(digest_hex), sig_path.read_bytes(), pubkey)
    return digest_hex


def _need_space(folder: Path, need: int = 0) -> None:
    free = shutil.disk_usage(folder).free
    if free < need + MIN_FREE_BYTES:
        raise UpdateError(f"not enough free disk space in {folder}: this step needs "
                          f"{(need + MIN_FREE_BYTES) / 1e9:.1f} GB and {free / 1e9:.1f} GB is free",
                          kind="no-space")


@contextlib.contextmanager
def _plain_disk_full():
    """A full disk as a sentence, not an errno."""
    try:
        yield
    except OSError as e:
        if e.errno not in (errno.ENOSPC, errno.EDQUOT):
            raise
        raise UpdateError(e.strerror or "the disk is full", kind="no-space") from e


def _copy(fin, fout, folder: Path) -> tuple[int, str]:
    """FIN -> FOUT (a file in FOLDER) one block at a time, so a package of any
    size needs 1 MB of memory. Returns what was written: (bytes, sha256)."""
    h, n = hashlib.sha256(), 0
    while chunk := fin.read(1 << 20):
        _need_space(folder, len(chunk))
        fout.write(chunk)
        h.update(chunk)
        n += len(chunk)
    fout.flush()
    return n, h.hexdigest()


@contextlib.contextmanager
def private_copy(tarball: Path, sig: Path, layout: Layout):
    """Copies of the package and signature in a 0700 dir beside the releases.
    The originals usually sit in a folder the service user can write; checking
    one file and unpacking another would make the signature check worthless."""
    import stat as _stat  # noqa: WPS433
    layout.releases.mkdir(parents=True, exist_ok=True)
    for pat in (".artifact-*", ".unpack-*"):  # left by a killed run
        for old in layout.releases.glob(pat):
            shutil.rmtree(old, ignore_errors=True)
    d = Path(tempfile.mkdtemp(prefix=".artifact-", dir=layout.releases))
    try:
        out = []
        for src, name in ((Path(tarball), Path(tarball).name), (Path(sig), "package.sig")):
            try:
                fd = os.open(src, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
            except OSError as e:
                raise UpdateError(f"cannot read {src.name}: {e.strerror}", kind="unreadable")
            with os.fdopen(fd, "rb") as fin:
                if not _stat.S_ISREG(os.fstat(fd).st_mode):
                    raise UpdateError(f"{src.name} is not a regular file", kind="unreadable")
                _need_space(d, os.fstat(fd).st_size)
                with _plain_disk_full(), open(d / name, "wb") as fout:
                    _copy(fin, fout, d)
            out.append(d / name)
        yield out[0], out[1]
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------------------
# unpack
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def _open_tar(tarball: Path, folder: Path):
    """The package as an open tar. A .zst one is unpacked to a nameless file in
    FOLDER first (gone when closed, or when this process dies)."""
    name = tarball.name
    if not name.endswith((".tar.zst", ".tzst")):
        with tarfile.open(str(tarball), mode="r:*") as tf:
            yield tf
        return
    zstd = shutil.which("zstd")
    if not zstd:
        raise UpdateError("artifact is .tar.zst but zstd is not installed")
    with tempfile.TemporaryFile(dir=folder) as raw:
        with subprocess.Popen([zstd, "-dcq", str(tarball)], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as p:
            try:
                _copy(p.stdout, raw, folder)
                err = p.stderr.read()
            except BaseException:
                p.kill()
                raise
        if p.returncode != 0:
            raise UpdateError(f"zstd failed: {err.decode(errors='replace')[:200]}")
        raw.seek(0)
        with tarfile.open(fileobj=raw, mode="r:") as tf:
            yield tf


def unpack(tarball: Path, layout: Layout,
           check: Optional[Callable[[dict], None]] = None) -> tuple[Path, dict]:
    """Extract into releases/<ver>. Refuses path traversal, links outside the
    tree, a missing/garbled manifest, or a files_sha256 mismatch. CHECK gets
    the manifest and may refuse it too, before anything on disk is replaced."""
    layout.releases.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".unpack-", dir=layout.releases))
    try:
        with _plain_disk_full(), _open_tar(tarball, tmp) as tf:
            members = tf.getmembers()
            tops = {m.name.split("/", 1)[0] for m in members if m.name not in ("", ".")}
            if len(tops) != 1:
                raise UpdateError(f"artifact must have exactly one top dir, found {sorted(tops)[:5]}")
            top = tops.pop()
            if not top.startswith("neo-"):
                raise UpdateError(f"artifact top dir must be neo-<version>, got {top!r}")
            for m in members:
                if m.name.startswith("/") or ".." in Path(m.name).parts:
                    raise UpdateError(f"unsafe path in artifact: {m.name!r}")
                if m.isdev():
                    raise UpdateError(f"device file in artifact: {m.name!r}")
                # The pre-3.12 extractall below has no link
                # filter, so a symlink/hardlink aimed outside the tree would be
                # written (and then followed by a later member). Refuse any
                # link whose target is absolute or climbs with "..", on every
                # Python, before anything is extracted.
                if m.issym() or m.islnk():
                    tgt = m.linkname or ""
                    if tgt.startswith("/") or ".." in Path(tgt).parts:
                        raise UpdateError(
                            f"link escapes the artifact: {m.name!r} -> {tgt!r}")
            _need_space(tmp, sum(m.size for m in members))
            try:
                tf.extractall(tmp, filter="data")
            except TypeError:  # python < 3.12
                tf.extractall(tmp)
        src = tmp / top
        manifest = read_manifest(src)
        if not manifest:
            raise UpdateError("artifact has no readable MANIFEST.json")
        ver = str(manifest.get("version") or "")
        if not VERSION_RE.match(ver) or top != f"neo-{ver}":
            raise UpdateError(f"manifest version {ver!r} does not match top dir {top!r}")
        for rel, want in (manifest.get("files_sha256") or {}).items():
            fp = src / rel
            if not fp.is_file() or sha256_file(fp) != want:
                raise UpdateError(f"files_sha256 mismatch for {rel}")
        if check:
            check(manifest)
        dest = layout.releases / ver
        if dest.exists():
            if dest == layout.current_release():
                raise UpdateError(f"version {ver} is already the running release",
                                  kind="already-running")
            why = _held(ver, _usage(layout))
            if why:
                raise UpdateError(f"version {ver} is already on this server and was not "
                                  f"replaced: {why}", kind="in-use")
            shutil.rmtree(dest)
        os.replace(src, dest)
        _harden_tree(dest)
        return dest, manifest
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _harden_tree(dest: Path) -> None:
    """Code is root-owned and not writable by the service user: the real
    boundary for 'Neo cannot edit its own code' (allow_neo_mods is the policy
    on top). Best effort when not root (tests)."""
    if os.geteuid() != 0:
        return
    for dirpath, dirnames, filenames in os.walk(dest):
        for n in dirnames + filenames:
            p = os.path.join(dirpath, n)
            with contextlib.suppress(OSError):
                os.lchown(p, 0, 0)
                if not os.path.islink(p):
                    st = os.lstat(p).st_mode
                    os.chmod(p, (st & 0o7777) & ~0o022)
    with contextlib.suppress(OSError):
        os.chown(dest, 0, 0)
        os.chmod(dest, 0o755)


def _safe_rel(name: str) -> str:
    """NAME as a clean release-relative path, or UpdateError."""
    parts = name.split("/")
    if (not name or name.startswith("/") or "\\" in name or "\0" in name
            or any(p in ("", ".", "..") for p in parts)):
        raise UpdateError(f"unsafe path in the local change: {name[:120]!r}")
    return name


def _inside(tree: Path, rel: str) -> Path:
    """TREE/REL, refusing to pass through a symlink."""
    cur = tree
    for part in rel.split("/")[:-1]:
        cur = cur / part
        if cur.is_symlink():
            raise UpdateError(f"the local change goes through a link: {rel}")
    return tree / rel


def next_local_version(layout: Layout, base: str) -> str:
    top = 0
    for p in layout.releases.iterdir():
        head, _, n = p.name.partition("+local.")
        if head == base and n.isdigit():
            top = max(top, int(n))
    return f"{base}+local.{top + 1}"


def compose_local(layout: Layout, base: Path, head: str, delta: Path) -> tuple[Path, dict]:
    """releases/<X>+local.<N>: a copy of the signed release BASE with the
    changes in DELTA (the tar ``neo_localmods.py export`` writes) applied.

    DELTA was produced by the service user, so nothing in it is trusted: only
    ordinary files, only clean relative paths, never a PROTECTED one."""
    manifest = read_manifest(base)
    if not manifest or manifest.get("local"):
        raise UpdateError(f"{base.name} is not a signed release")
    ver = str(manifest["version"])
    if delta.stat().st_size > LOCAL_MAX_BYTES:
        raise UpdateError("the local change is too large")
    py = tuple(v for v in (manifest.get("python") or {}).values() if isinstance(v, str))
    tmp = Path(tempfile.mkdtemp(prefix=".local-", dir=layout.releases))
    try:
        tree = tmp / "tree"
        skip = {str(base / v) for v in VENV_LINKS} | {str(base / ".neo-layout")} \
            | {str(base / d) for d in DATA_LINKS} | {str(base / e) for e in ENV_LINKS}

        def ignore(d, names):
            return [n for n in names if n == "__pycache__" or os.path.join(d, n) in skip]
        shutil.copytree(base, tree, symlinks=True, ignore=ignore)
        sums = dict(manifest.get("files_sha256") or {})
        try:
            with tarfile.open(str(delta), mode="r:") as tf:
                first = tf.next()
                if first is None or first.name != "delta.json" or not first.isreg() \
                        or first.size > 16 * 1024 * 1024:
                    raise UpdateError("the local change has no delta.json")
                info = json.loads(tf.extractfile(first).read())
                if info.get("head") != head or info.get("base") != ver:
                    raise UpdateError("the local change was built for a different release or commit")
                deletes = [_safe_rel(str(p)) for p in info.get("delete") or []]
                bad = protected_paths(deletes, py)
                if bad:
                    raise UpdateError(f"a local change may not touch: {', '.join(bad[:5])}")
                for rel in deletes:
                    p = _inside(tree, rel)
                    if p.is_symlink() or p.is_file():
                        p.unlink()
                    sums.pop(rel, None)
                n = total = 0
                while (m := tf.next()) is not None:  # `for m in tf` starts over at delta.json
                    n, total = n + 1, total + m.size
                    if n > LOCAL_MAX_FILES or total > LOCAL_MAX_BYTES:
                        raise UpdateError("the local change is too large")
                    if not m.isreg() or not m.name.startswith("files/"):
                        raise UpdateError(f"a local change may only hold ordinary files: {m.name[:120]!r}")
                    rel = _safe_rel(m.name[len("files/"):])
                    if protected_paths([rel], py):
                        raise UpdateError(f"a local change may not touch: {rel}")
                    dest = _inside(tree, rel)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if dest.is_symlink() or dest.is_file():
                        dest.unlink()
                    with open(dest, "xb") as f:
                        shutil.copyfileobj(tf.extractfile(m), f)
                    os.chmod(dest, 0o755 if m.mode & 0o100 else 0o644)
                    sums[rel] = sha256_file(dest)
        except (tarfile.TarError, ValueError, OSError) as e:
            raise UpdateError(f"the local change cannot be applied: {type(e).__name__}: {e}")
        newver = next_local_version(layout, ver)
        manifest.update(version=newver, files_sha256=sums,
                        local={"base": ver, "head": head, "at": now_iso()})
        (tree / "MANIFEST.json").write_text(json.dumps(manifest, indent=1, sort_keys=True))
        dest = layout.releases / newver
        os.replace(tree, dest)
        _harden_tree(dest)
        os.chmod(dest, 0o755)
        os.utime(dest)
        return dest, manifest
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def link_data_dirs(release: Path, layout: Layout, service_user: Optional[str] = None) -> None:
    """Replace in-tree mutable dirs with symlinks into the data dir, seeding
    the data dir from the release's copy the first time."""
    for rel, drel in DATA_LINKS.items():
        src = release / rel
        target = layout.data / drel
        if src.is_symlink():
            src.unlink()
        if src.is_dir():
            if not target.exists():
                shutil.copytree(src, target, symlinks=True)
            else:  # seed files the data dir does not have yet; never overwrite
                for p in src.rglob("*"):
                    t = target / p.relative_to(src)
                    if p.is_dir():
                        t.mkdir(parents=True, exist_ok=True)
                    elif not t.exists():
                        t.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(p, t)
            shutil.rmtree(src)
        target.mkdir(parents=True, exist_ok=True)
        src.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, src)
        if service_user and os.geteuid() == 0:
            subprocess.run(["chown", "-R", f"{service_user}:{service_user}", str(target)],
                           check=False)
    for rel in ENV_LINKS:
        p = release / rel
        if p.parent.is_dir() and not p.exists() and not p.is_symlink():
            os.symlink(layout.env_file, p)


# ---------------------------------------------------------------------------
# venvs — shared by requirements hash so an update with unchanged deps is
# instant and a rollback's venv still exists
# ---------------------------------------------------------------------------

# (venv name, release-relative requirements, release-relative venv link). The
# app venv every unit runs is <release>/.venv; the voice channel has its own
# (its pipeline pins conflict with the app's) and is built only when the
# voice unit is installed.
APP_VENV = ("app", "requirements.txt", ".venv")
VOICE_VENV = ("voice", "neo/channels/voice/requirements.txt", "neo/channels/voice/.venv")
VENV_LINKS = (APP_VENV[2], VOICE_VENV[2])


def requirements_for(release: Path, manifest: dict, name: str) -> Optional[Path]:
    """Manifest ``python: {"app": "<file>"}`` overrides; else the default
    requirements file for that venv (a -lock variant wins)."""
    spec = {"app": APP_VENV, "voice": VOICE_VENV}[name]
    py = manifest.get("python") or {}
    cand = []
    v = py.get(name)
    if isinstance(v, str) and v:
        cand.append(release / v)
    default = release / spec[1]
    cand += [default.with_name(default.stem + "-lock.txt"), default]
    for c in cand:
        if c.is_file():
            return c
    return None


def voice_installed() -> bool:
    return (SYSTEMD_DIR / "neo-voice.service").exists()


def ensure_venvs(release: Path, manifest: dict, layout: Layout,
                 run: Callable[..., Any] = subprocess.run, voice: Optional[bool] = None) -> dict:
    out = {}
    layout.venvs.mkdir(parents=True, exist_ok=True)
    specs = [APP_VENV]
    if voice if voice is not None else voice_installed():
        specs.append(VOICE_VENV)
    for name, _req, rel_link in specs:
        req = requirements_for(release, manifest, name)
        if req is None:
            continue
        h = hashlib.sha256(req.read_bytes()).hexdigest()[:12]
        venv = layout.venvs / f"{name}-{h}"
        if not (venv / ".neo-complete").exists():
            if venv.exists():
                shutil.rmtree(venv)
            _run_checked(run, [sys.executable if os.environ.get("NEO_VENV_PYTHON") is None
                               else os.environ["NEO_VENV_PYTHON"], "-m", "venv", str(venv)],
                         f"venv {name}")
            _run_checked(run, [str(venv / "bin" / "pip"), "install", "-q", "--upgrade", "pip"],
                         f"pip upgrade {name}")
            _run_checked(run, [str(venv / "bin" / "pip"), "install", "-q", "-r", str(req)],
                         f"pip install {name}")
            (venv / ".neo-complete").write_text(now_iso())
        link = release / rel_link
        if link.is_symlink() or link.exists():
            if link.is_dir() and not link.is_symlink():
                shutil.rmtree(link)
            else:
                link.unlink()
        link.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(venv, link)
        out[name] = str(venv)
    if "app" in out:
        out["browsers"] = ensure_browsers(Path(out["app"]), layout, run)
    return out


def browsers_dir(layout: Layout) -> Path:
    """Playwright's browser builds: one shared, root-owned, world-readable dir
    under the prefix (read by the pane, the session worker and the app
    sandbox). Recorded in .neo-layout as PLAYWRIGHT_BROWSERS_PATH."""
    return Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or (layout.root / "ms-playwright"))


def ensure_browsers(venv: Path, layout: Layout, run: Callable[..., Any] = subprocess.run) -> str:
    """Download Chromium for the app venv's Playwright (idempotent: a no-op
    when the build is already there). NOT fatal: a box with no browser still
    serves every non-browser turn, so a failed download is reported, never a
    failed install."""
    py = venv / "bin" / "python"
    if not py.exists():
        return "skipped: no app venv"
    dest = browsers_dir(layout)
    dest.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(dest, 0o755)
    r = run([str(py), "-m", "playwright", "install", "chromium"], capture_output=True,
            text=True, cwd="/",  # -m also looks for modules in the current folder
            env={**os.environ, "PLAYWRIGHT_BROWSERS_PATH": str(dest)})
    if getattr(r, "returncode", 1) != 0:
        tail = ((getattr(r, "stderr", "") or "") + (getattr(r, "stdout", "") or ""))[-300:]
        return f"error: {tail.strip()}"
    return str(dest)


def write_layout(release: Path, layout: Layout, service_user: str) -> Path:
    """<release>/.neo-layout: where this install keeps its data and config,
    read by neo.core.paths and every shell tool (KEY=VALUE)."""
    env = read_env_file(layout.env_file)
    home = layout.current
    lines = {
        "NEO_HOME": str(home),
        "NEO_DATA": str(layout.data),
        "NEO_ENV_FILE": str(layout.env_file),
        "NEO_USER": env.get("NEO_USER") or service_user,
        "NEO_PYTHON": str(home / ".venv" / "bin" / "python"),
        "NEO_CREDS_DIR": env.get("NEO_CREDS_DIR") or str(layout.data / "credentials"),
        "PLAYWRIGHT_BROWSERS_PATH": env.get("PLAYWRIGHT_BROWSERS_PATH") or str(browsers_dir(layout)),
    }
    f = release / ".neo-layout"
    f.write_text("# written by neo_update.py; the install's layout\n"
                 + "".join(f"{k}={v}\n" for k, v in lines.items()))
    with contextlib.suppress(OSError):
        os.chmod(f, 0o644)
    return f


def render_template(text: str, layout: Layout, service_user: str) -> str:
    """Fill a unit template's @NEO_*@ placeholders (install.sh does the same
    with sed; keep the two in step)."""
    home = layout.current
    for k, v in (("@NEO_VENV@", str(home / ".venv")), ("@NEO_HOME@", str(home)),
                 ("@NEO_PREFIX@", str(layout.root)), ("@NEO_DATA@", str(layout.data)),
                 ("@NEO_ETC@", str(layout.etc)), ("@NEO_USER@", service_user)):
        text = text.replace(k, v)
    left = re.findall(r"@NEO_[A-Z_]+@", text)
    if left:
        raise UpdateError(f"unit template has unknown placeholder(s): {sorted(set(left))}")
    return text


def render_units(release: Path, layout: Layout, service_user: str,
                 systemd_dir: Optional[Path] = None) -> list[str]:
    """Re-render the release's unit templates: every core unit, and each
    optional unit that is already installed (selection is install.sh's job).
    Returns the units whose file changed."""
    sd = systemd_dir or SYSTEMD_DIR
    src = release / "neo" / "install" / "units"
    changed = []
    for tmpl in sorted(src.glob("*")) + sorted((src / "optional").glob("*")):
        if not tmpl.is_file() or tmpl.suffix not in (".service", ".timer", ".path"):
            continue
        dest = sd / tmpl.name
        if tmpl.parent.name == "optional" and not dest.exists():
            continue
        body = render_template(tmpl.read_text(), layout, service_user)
        try:
            if dest.read_text() == body:
                continue
        except OSError:
            pass
        tmp = dest.with_name(f".{dest.name}.neo-tmp")
        tmp.write_text(body)
        os.chmod(tmp, 0o644)
        os.replace(tmp, dest)
        changed.append(tmpl.name)
    return changed


NGINX_APPS = "/etc/nginx/conf.d/echo-managed.conf"      # app_service.NGINX_CONF
SETUP_BIN = Path(os.environ.get("NEO_SETUP_BIN") or "/usr/local/bin/neo-setup")


def render_setup(release: Path, layout: Layout, service_user: str,
                 dest: Optional[Path] = None) -> bool:
    """Refresh the installed neo-setup (install.sh put it there; it runs as
    root). Only when it is already installed. True when it changed."""
    dest = dest or SETUP_BIN
    src = release / "neo" / "install" / "neo-setup"
    if not src.is_file() or not dest.is_file():
        return False
    body = render_template(src.read_text(), layout, service_user)
    if dest.read_text() == body:
        return False
    tmp = dest.with_name(f".{dest.name}.neo-tmp")
    tmp.write_text(body)
    os.chmod(tmp, 0o755)
    os.replace(tmp, dest)
    return True


APP_LAUNCHER = Path("/usr/local/lib/neo-app-launcher")
_LAUNCHER_VERSION = re.compile(rb"^VERSION = (\d+)$", re.M)
_LAUNCHER_FILES = ("app_launcher_install.py", "app_launcher_root.py")


def refresh_app_launcher(release: Path, dest: Optional[Path] = None,
                         run: Callable = subprocess.run) -> bool:
    """Refresh the installed stored-app launcher (runs as root) from a SIGNED
    release, by that release's own installer: launcher, config and sandbox
    users change together. Only when it is already installed, never from a
    local change, never to an older version. Both files are read once, checked
    against the signed manifest, and run from a private copy. Best effort: the
    installed launcher stays when anything is off. True when it changed."""
    dest = dest or APP_LAUNCHER
    installed = dest / "neo_app_launcher"
    manifest = read_manifest(release) or {}
    if manifest.get("local") or not installed.is_file():
        return False
    sums = manifest.get("files_sha256") or {}
    try:
        body = {n: (release / "tools" / n).read_bytes() for n in _LAUNCHER_FILES}
        old = installed.read_bytes()
        cfg = json.loads((dest / "config.json").read_text())
    except (OSError, ValueError):
        return False
    digest = {n: hashlib.sha256(b).hexdigest() for n, b in body.items()}
    if any(sums.get(f"tools/{n}") != digest[n] for n in body):
        return False
    new = body["app_launcher_root.py"]
    new_v, old_v = _LAUNCHER_VERSION.search(new), _LAUNCHER_VERSION.search(old)
    if new == old or not new_v or (old_v and int(new_v[1]) < int(old_v[1])):
        return False
    # What the administrator chose at install time stays chosen.
    users = cfg.get("apps_users") or []
    keep = [x for p in cfg.get("hide") or [] for x in ("--hide", p)]
    keep += [x for n in cfg.get("without") or [] for x in ("--without", n)]
    if users:
        keep += ["--apps-user", re.sub(r"-[0-9]+$", "", users[0])]
    tmp = Path(tempfile.mkdtemp(prefix=".refresh-", dir=dest))   # 0700
    try:
        for n, b in body.items():
            (tmp / n).write_bytes(b)
            os.chmod(tmp / n, 0o600)
        r = run([sys.executable, "-I", str(tmp / "app_launcher_install.py"),
                 "--release", str(release), "--launcher-sha256",
                 digest["app_launcher_root.py"], *keep],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"app launcher not refreshed: {e}", file=sys.stderr)
        return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if r.returncode != 0:
        print(f"app launcher not refreshed: {(r.stderr or '').strip()[:300]}", file=sys.stderr)
    return r.returncode == 0


def secure_turns(release: Path, layout: Layout, service_user: str,
                 run: Callable = subprocess.run) -> list[str]:
    """Root, on every update: the accounts turns run under, the settings file that
    keeps the send guards on, and the firewall rules for those accounts. The scripts come from a SIGNED release, checked
    against its manifest, and run from a private copy. What fails is said out loud
    with the command to run: without the accounts Neo refuses turns, it does not run
    them under its own account. Without the firewall turns run, and Settings says so."""
    manifest = read_manifest(release) or {}
    if manifest.get("local"):
        # Root runs nothing out of a release that this server changed itself.
        print("NOT CHECKED: the turn accounts, the send guards and the turn firewall, because this release has "
              "local changes. If Neo refuses to run turns, put a signed release on and update "
              "again.", file=sys.stderr)
        return []
    sums, done = manifest.get("files_sha256") or {}, []
    env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8",
           "NEO_HOME": str(layout.current), "NEO_DATA": str(layout.data),
           "NEO_USER": service_user}
    # The service can write neo.env, and root is about to put this group in a sudo
    # rule: only a name that says it is for turns counts, never "sudo" or "root".
    conf = read_env_file(layout.env_file)
    for k in ("NEO_TURN_USER_PREFIX", "NEO_TURN_GROUP"):
        if re.fullmatch(r"[a-z][a-z0-9]*-turns?-?", conf.get(k) or ""):
            env[k] = conf[k]
    # Neo itself still reads the old ECHO_ name, so the firewall must follow it too.
    wall_group = conf.get("NEO_TURN_GROUP") or conf.get("ECHO_TURN_GROUP") or "neo-turns"
    odd_group = "" if re.fullmatch(r"[a-z][a-z0-9]*-turns?-?", wall_group) else wall_group
    for name, argv, what in (
            ("turn_users_provision.sh", ["/bin/bash", "{}", "16"], "the turn accounts"),
            ("managed_settings_install.py",
             [sys.executable, "-I", "{}", "--code-dir", str(layout.current)],
             "the send guards for every AI session on this server"),
            ("turn_firewall.py",
             [sys.executable, "-I", "{}", "install", "--env-file", str(layout.env_file),
              "--group", "neo-turns" if odd_group else wall_group, "--service-user", service_user],
             "the firewall that keeps turns off this server's inner networks")):
        src, why = release / "tools" / name, ""
        tmp = Path(tempfile.mkdtemp(prefix="neo-root-"))   # 0700
        try:
            # The accounts' script installs the helper that lies next to it.
            files = [name, *(["turn_stop_root.py"] if name == "turn_users_provision.sh" else [])]
            bodies = {n: (release / "tools" / n).read_bytes() for n in files}
            if name == "turn_firewall.py" and odd_group:
                # Rules for the default group would leave the real accounts open and show "on".
                why = (f"the turn group {odd_group[:40]!r} in neo.env is not a name an update uses; "
                       "give the right one after --group")
            elif any(sums.get(f"tools/{n}") != hashlib.sha256(b).hexdigest()
                     for n, b in bodies.items()):
                why = "the file is not the one the release was signed with"
            else:
                for n, b in bodies.items():
                    (tmp / n).write_bytes(b)
                r = run([a.replace("{}", str(tmp / name)) for a in argv], env=env,
                        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
                why = "" if r.returncode == 0 else ((r.stderr or r.stdout or "").strip()[-300:]
                                                    or f"exit {r.returncode}")
        except (OSError, subprocess.SubprocessError) as e:
            why = str(e)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if why:
            print(f"NOT SET UP: {what} ({why}). As root, run: "
                  f"{shlex.join(argv).replace('{}', str(src)).replace(chr(39), '')}",
                  file=sys.stderr)
        else:
            done.append(name.split(".")[0])
    return done


TURN_STOP = Path("/usr/local/lib/neo-turn-stop")


def refresh_turn_stop(release: Path, dest: Optional[Path] = None) -> bool:
    """The helper that stops a turn account's work (runs as root), from a SIGNED
    release: only when it is installed, never from a local change, never an older one."""
    dest = dest or TURN_STOP
    manifest = read_manifest(release) or {}
    if manifest.get("local") or not dest.is_file():
        return False
    try:
        new, old = (release / "tools/turn_stop_root.py").read_bytes(), dest.read_bytes()
    except OSError:
        return False
    signed = (manifest.get("files_sha256") or {}).get("tools/turn_stop_root.py")
    new_v, old_v = _LAUNCHER_VERSION.search(new), _LAUNCHER_VERSION.search(old)
    if (new == old or signed != hashlib.sha256(new).hexdigest() or not new_v
            or (old_v and int(new_v[1]) < int(old_v[1]))):
        return False
    tmp = dest.with_name(f".{dest.name}.neo-tmp")
    try:
        tmp.unlink(missing_ok=True)
        tmp.write_bytes(new)
        os.chmod(tmp, 0o755)
        os.replace(tmp, dest)
    except OSError as e:
        print(f"stop helper not refreshed: {e}", file=sys.stderr)
        return False
    return True


def publish_spa(release: Path, layout: Layout) -> Optional[Path]:
    """Copy <release>/web/dist into the web root nginx serves (swap via a
    sibling dir, so nginx never sees a half-copied tree). No-op when the
    release has no built SPA (the smoke check fails that release anyway)."""
    dist = release / "web" / "dist"
    if not (dist / "index.html").is_file():
        return None
    root = layout.web_root
    root.parent.mkdir(parents=True, exist_ok=True)
    for left in (".new", ".prev"):  # an older updater's
        shutil.rmtree(root.with_name(root.name + left), ignore_errors=True)
    # The service user usually owns the parent folder and could swap the copy
    # for a link halfway. So build it in a private folder reached through an
    # open descriptor, which keeps meaning that folder whatever its name does.
    stage = tempfile.mkdtemp(prefix=f".{root.name}-", dir=root.parent)  # 0700
    try:
        fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            st = os.fstat(fd)
            if st.st_uid != os.geteuid() or st.st_mode & 0o077:
                raise UpdateError(f"{stage} was replaced while the web app was being copied")
            inside = Path(f"/proc/self/fd/{fd}")
            shutil.copytree(dist, inside / "new", symlinks=False)
            os.chmod(inside / "new", 0o755)
            if os.path.lexists(root):  # also a link to nothing
                os.replace(root, inside / "old")
            os.replace(inside / "new", root)
        finally:
            os.close(fd)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return root


def _run_checked(run, cmd, what):
    # "/": python -m also looks for modules in the current folder.
    r = run(cmd, capture_output=True, text=True, cwd="/")
    if getattr(r, "returncode", 1) != 0:
        tail = ((getattr(r, "stderr", "") or "") + (getattr(r, "stdout", "") or ""))[-400:]
        raise UpdateError(f"{what} failed: {tail.strip()}")


# ---------------------------------------------------------------------------
# DB snapshot / restore (sqlite backup API — consistent even with WAL)
# ---------------------------------------------------------------------------

def find_dbs(layout: Layout) -> list[Path]:
    dbs = []
    # os.path, not Path: a link that leads to a name too long is "not there", never an error
    for folder in (layout.data, layout.data / "web-data", layout.data / "voice"):
        if os.path.isdir(folder):
            dbs += [p for p in sorted(folder.glob("*.db")) if os.path.isfile(p)]
    # Root copies these. A link may lead elsewhere (another disk), but only to a
    # file of the user who owns the data folder.
    own, home = os.stat(layout.data).st_uid, layout.data.resolve()
    ok = []
    for p in dbs:
        try:
            mine = p.resolve() == home / p.relative_to(layout.data) or p.stat().st_uid == own
        except (OSError, RuntimeError):     # gone, or made a loop, since the look above
            continue
        if mine:
            ok.append(p)
        else:
            _say(f"not backing up {p}: it links to a file of another user")
    return ok


_SNAPSHOT_NAME = re.compile(r"^\d{8}T\d{6}Z-")  # what snapshot_dbs makes; prune deletes nothing else


def db_room(layout: Layout) -> list[tuple[Path, int]]:
    """What a backup of the databases needs, by folder: each is copied beside itself
    first, by the service user, and from there to the snapshots."""
    sizes = [0]
    for p in find_dbs(layout):
        with contextlib.suppress(OSError):
            st = os.stat(p)
            sizes.append(min(st.st_size, st.st_blocks * 512))   # a file with holes is not that big
    if os.stat(layout.data).st_dev == os.stat(layout.snapshots).st_dev:
        return [(layout.snapshots, sum(sizes) + max(sizes))]
    return [(layout.snapshots, sum(sizes)), (layout.data, max(sizes))]


MIGRATIONS_APPLIED = "migrations-applied.json"  # in the data dir: the migrations these databases have had


def _migrations_applied(path: Path) -> str:
    with contextlib.suppress(OSError):
        return read_plain(path)
    return "[]"


def snapshot_dbs(layout: Layout, label: str, skipped: Optional[list[str]] = None) -> Path:
    """SKIPPED tells the caller of files that are no database Neo can read."""
    layout.snapshots.mkdir(mode=0o700, parents=True, exist_ok=True)
    snap = layout.snapshots / f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{label}"
    snap.mkdir(parents=True, exist_ok=False)
    os.chmod(snap, 0o700)
    try:
        index, end = {}, time.monotonic() + DB_LIMIT_S
        for db in find_dbs(layout):
            rel = str(db.relative_to(layout.data))
            dst = snap / f"{len(index)}-{rel.replace('/', '__')}"  # a/b.db and a__b.db must not share a copy
            try:
                st = db.stat()
            except FileNotFoundError:
                continue
            why = copy_db(layout.data, db, dst, end)
            if why:
                if db == layout.state_db:
                    raise UpdateError(f"cannot back up {rel}: {why}")
                _say(f"not backing up {db}: {why}")
                if skipped is not None:
                    skipped.append(f"{rel} ({why})")
                continue
            index[rel] = {"file": dst.name, "uid": st.st_uid, "gid": st.st_gid,
                          "mode": st.st_mode & 0o7777,
                          "size": dst.stat().st_size, "sha256": sha256_file(dst)}
        (snap / MIGRATIONS_APPLIED).write_text(_migrations_applied(layout.data / MIGRATIONS_APPLIED))
        (snap / "index.json").write_text(json.dumps(index, indent=2))
    except Exception:
        shutil.rmtree(snap, ignore_errors=True)  # no use, and it would push out a good one
        raise
    return snap


# These run as the owner of the data dir, never as root: every folder on the way to
# the DB belongs to that user, who can put a link there at any moment. And SQLite
# opened by root gives the -wal and -shm it finds beside a database to that user.
_OPEN_DB = """
import os, sqlite3, stat, urllib.parse
def open_db(db, wait):
    real = os.path.realpath(db)  # SQLite looks beside the file itself, not beside a link to it
    for name in (real, *(real + side for side in ("-journal", "-wal", "-shm"))):
        try:    # SQLite would wait for ever at a named pipe
            if not stat.S_ISREG(os.lstat(name).st_mode):
                raise sqlite3.OperationalError(name + " is not a regular file; move it away and try again")
        except FileNotFoundError:   # a running Neo makes and deletes them
            pass
    # quoted: in an address, ? and %2F in a file's name would choose another file
    return sqlite3.connect("file:" + urllib.parse.quote(os.fsencode(db)) + "?mode=ro", uri=True, timeout=wait)
"""
_COPY_DB = _OPEN_DB + """
import glob, shutil, sys, tempfile
os.umask(0o077)
src, data = sys.argv[1:]
if os.path.exists(src) and not os.access(src, os.R_OK):
    sys.exit(13)
for old in glob.glob(glob.escape(data) + "/.neo-copy-*"):
    shutil.rmtree(old, ignore_errors=True)
tmp = None
try:
    a = open_db(src, 30)
    tmp = tempfile.mkdtemp(prefix=".neo-copy-", dir=data)
    b = sqlite3.connect(tmp + "/db")
    a.backup(b)
    b.close()
    a.close()
    with open(tmp + "/db", "rb") as f:
        shutil.copyfileobj(f, sys.stdout.buffer)
    sys.stdout.buffer.flush()
except (sqlite3.Error, OSError) as e:
    if isinstance(e, sqlite3.DatabaseError) and not isinstance(e, sqlite3.OperationalError):
        sys.exit(14)    # damaged, or no database at all
    sys.exit(str(e) or type(e).__name__)
finally:
    if tmp:
        shutil.rmtree(tmp, ignore_errors=True)
"""
_READ_ROW = _OPEN_DB + """
import json, sys
db, wait, sql, args = sys.argv[1:]
try:
    c = open_db(db, int(wait))
    row = c.execute(sql, json.loads(args)).fetchone()
    c.close()
except (sqlite3.Error, OSError) as e:
    sys.exit(str(e) or type(e).__name__)
print(json.dumps(row))
"""
_RESTORE_DB = """
import contextlib, os, shutil, sys
os.umask(0o077)
dst = os.path.realpath(sys.argv[1])
os.makedirs(os.path.dirname(dst), exist_ok=True)
tmp = dst + ".restoring"
with contextlib.suppress(FileNotFoundError):
    os.unlink(tmp)
with open(tmp, "xb") as f:
    shutil.copyfileobj(sys.stdin.buffer, f)
    f.flush()
    os.fsync(f.fileno())
os.chmod(tmp, int(sys.argv[2], 8))
for s in ("-wal", "-shm"):
    with contextlib.suppress(FileNotFoundError):
        os.unlink(dst + s)
os.replace(tmp, dst)
"""


def plain(text: str) -> str:
    return "".join(c if c in "\n\t" or c.isprintable() else "?" for c in text)


class _Plain:
    """A stream that shows no control characters: Neo's account can write much of
    what these programs print, and those characters steer the terminal."""

    def __init__(self, stream):
        self._stream = stream

    def write(self, text: str) -> int:
        return self._stream.write(plain(text))

    def __getattr__(self, name):
        return getattr(self._stream, name)


def plain_output() -> None:
    sys.stdout, sys.stderr = _Plain(sys.stdout), _Plain(sys.stderr)


# That user can stop the step that runs as them, so root does not wait for ever: this
# long for all databases together, well under neo-updater.service's own limit.
DB_LIMIT_S = 1200


def _as_data_owner(data: Path, code: str, *args: str, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, end: Optional[float] = None) -> tuple[int, str]:
    """Run CODE as the owner of the data dir: its exit code, and the last line it complained with."""
    own = os.stat(data)
    left = DB_LIMIT_S if end is None else max(0.1, end - time.monotonic())
    who: dict = {}
    if os.geteuid() == 0 and own.st_uid != 0:
        who = {"user": own.st_uid, "group": own.st_gid, "extra_groups": []}
    # A file, not a pipe: a process the step leaves behind would hold a pipe open.
    with tempfile.TemporaryFile() as err:
        try:
            r = subprocess.run([sys.executable, "-I", "-c", code, *args], stdin=stdin, stdout=stdout,
                               stderr=err, cwd="/", start_new_session=True, timeout=left,
                               env=bare_env(), **who)
        except subprocess.TimeoutExpired:
            raise UpdateError("reading or copying a database took longer than allowed") from None
        err.seek(max(0, err.seek(0, os.SEEK_END) - 1200))
        said = plain(err.read(1200).decode(errors="replace")).strip().splitlines()
        return r.returncode, (said or [f"exit {r.returncode}"])[-1][-300:]


def copy_db(data: Path, db: Path, dst: Path, end: Optional[float] = None) -> str:
    """A consistent copy of `db`, read as the owner of the data dir, at the new file `dst` in
    a folder of root's own. Not empty: there is no copy, because the file is no good."""
    with open(dst, "xb") as out:
        code, said = _as_data_owner(data, _COPY_DB, str(db), str(data), stdout=out, end=end)
    if code in (13, 14):
        dst.unlink()
        return "Neo's own account cannot read it" if code == 13 else "it is damaged or not a database"
    if code != 0:
        raise UpdateError(f"cannot back up {db.relative_to(data)}: {said}")
    return ""


def put_db(data: Path, src, dst: Path, mode: int, end: Optional[float] = None) -> None:
    """Put the database in the open file `src` at `dst`, as the owner of the data dir."""
    try:
        code, said = _as_data_owner(data, _RESTORE_DB, str(dst), oct(mode & 0o777), stdin=src, end=end)
    except UpdateError as e:
        code, said = 1, str(e)
    if code != 0:
        raise UpdateError(f"could not put {dst.name} back: {said}")


def _open_snapshot(layout: Layout, snap: Path) -> int:
    """An open folder stays that folder. An update started by an older updater kept its
    snapshot in the data dir, whose owner can make a link of any folder in it."""
    try:
        if snap.parent == layout.snapshots:
            return os.open(snap, os.O_RDONLY | os.O_DIRECTORY)
        fd = os.open(snap.parent.parent, os.O_RDONLY | os.O_DIRECTORY)
        for name in (snap.parent.name, snap.name):
            up = fd
            try:
                fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=up)
            finally:
                os.close(up)
        return fd
    except OSError as e:
        raise UpdateError(f"the backup {snap} is a link or cannot be opened, so nothing was put back "
                          f"({e.strerror})", kind="damaged-backup") from e


def read_snapshot(folder: Path, snap: Path, end: float) -> dict:
    """The index of a backup that is whole: nothing is put back from a damaged one."""
    try:
        index = json.loads(read_plain(folder / "index.json"))
        for meta in index.values():
            p = folder / Path(meta["file"]).name
            # Opened once and only then looked at: an older updater's backup is in Neo's
            # folder, and reading a named pipe or a file without end would never stop.
            with os.fdopen(os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
                st, h = os.fstat(f.fileno()), hashlib.sha256()
                if not stat.S_ISREG(st.st_mode):
                    raise ValueError(f"{p.name} is not a plain file")
                if "sha256" not in meta:    # an updater before this one kept no size and checksum
                    continue
                while st.st_size == meta["size"] and (chunk := f.read(1 << 20)):
                    h.update(chunk)
                    if time.monotonic() > end:
                        raise UpdateError(f"checking the backup {snap} took too long, so nothing was put back")
                if h.hexdigest() != meta["sha256"]:
                    raise ValueError(f"{p.name} is not as it was written")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as e:
        raise UpdateError(f"the backup {snap} is damaged, so nothing was put back ({e})",
                          kind="damaged-backup") from e
    return index


def restore_snapshot(layout: Layout, snap: Path, restored: Optional[list[str]] = None) -> list[str]:
    """RESTORED also tells the caller of a restore that failed what was put back."""
    restored = [] if restored is None else restored
    folder, end = _open_snapshot(layout, snap), time.monotonic() + DB_LIMIT_S
    try:
        index = read_snapshot(Path(f"/proc/self/fd/{folder}"), snap, end)
        for rel, meta in index.items():
            # An update started by an older updater kept its snapshot in the data
            # dir: hand back a database from it, never another file.
            fd = os.open(Path(meta["file"]).name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            with os.fdopen(fd, "rb") as src:
                head = src.read(16)
                if head and head != b"SQLite format 3\0":
                    raise UpdateError(f"{snap.name}: the copy of {rel} is not a database", kind="damaged-backup")
                os.lseek(src.fileno(), 0, os.SEEK_SET)
                put_db(layout.data, src, layout.data / rel, meta["mode"], end)
            restored.append(rel)
        # The list goes back with the databases: a migration left on it would never
        # run again on them. An updater before this one kept no copy of it.
        try:
            was = read_plain(Path(f"/proc/self/fd/{folder}") / MIGRATIONS_APPLIED)
            if was != _migrations_applied(layout.data / MIGRATIONS_APPLIED):
                write_in_data(layout.data / MIGRATIONS_APPLIED, was)
        except FileNotFoundError:
            pass
        except OSError as e:    # the databases are back; this must not stop the rest of the undo
            _say(f"the list of applied migrations was not put back: {e}")
    finally:
        os.close(folder)
    # A DB created by the failed release (absent from the snapshot) is left
    # alone: deleting data is never the updater's call.
    return restored


# ---------------------------------------------------------------------------
# org settings (D's org_kv), read straight from SQLite — the updater must not
# import the app it is about to replace
# ---------------------------------------------------------------------------

def _db_row(layout: Layout, sql: str, *args: Any, wait: int = 5) -> Optional[list]:
    """The first row, read as the owner of the data dir. sqlite3.Error when it cannot be."""
    try:
        with tempfile.TemporaryFile() as out:
            code, said = _as_data_owner(layout.data, _READ_ROW, str(layout.state_db), str(wait), sql,
                                        json.dumps(args), stdout=out, end=time.monotonic() + wait + 30)
            out.seek(0)
            if code == 0:
                return json.loads(out.read(1 << 20))
    except (OSError, ValueError, UpdateError) as e:
        said = str(e)
    raise sqlite3.OperationalError(said)


def org_setting(layout: Layout, key: str, default: Any) -> Any:
    try:
        row = _db_row(layout, "SELECT value FROM org_kv WHERE key = ?", key)
    except sqlite3.Error:
        return default
    if not row or row[0] is None:
        return default
    raw = row[0]
    try:
        val = json.loads(raw)
    except (TypeError, ValueError):
        val = raw
    except RecursionError:
        return default
    if isinstance(default, bool):
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)
    return default if isinstance(default, str) and not isinstance(val, str) else val


def _ask(url: str, limit_s: float = 20) -> tuple[int, bytes]:
    """Status and body of a page of the running Neo, which can also answer without end."""
    got: list = []

    def go():
        try:
            with urllib.request.urlopen(url, timeout=10) as r:
                got.append((r.status, r.read(1 << 20)))
        except Exception as e:  # noqa: BLE001 — raised below, where it is waited for
            got.append(e)
    t = threading.Thread(target=go, daemon=True)
    t.start()
    t.join(limit_s)
    res = got[0] if got else TimeoutError(f"no complete answer in {limit_s:.0f}s")
    if isinstance(res, Exception):
        raise res
    return res


def in_window(window: str, now: Optional[_dt.datetime] = None) -> bool:
    """'02:00-05:00' in the instance's local time (TZ env); wraps midnight."""
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$", window or "")
    if not m:
        return True  # no/garbled window = any time
    h1, m1, h2, m2 = map(int, m.groups())
    now = now or _dt.datetime.now()
    cur = now.hour * 60 + now.minute
    a, b = h1 * 60 + m1, h2 * 60 + m2
    return a <= cur < b if a <= b else (cur >= a or cur < b)


# app_private_net.IN_LAUNCHER, in the unit of every app with a private network.
NET_LAUNCHER = "/opt/neo-app/net_launcher.py"  # install-path-ok: inside the app's own sandbox
SUDOERS_DIR = Path("/etc/sudoers.d")  # install-path-ok: fixed OS sudoers dir
WIDE_ASIDE = "neo-units.wide-right-removed"    # sudo reads no file with a dot in its name
# tools/sudoers/neo-units, as Neo shipped it until 2026-12.
_WIDE_RULES = r"""Cmnd_Alias NEO_UNIT_CONTROL = \
    /usr/bin/systemctl ^(start|stop|restart|reset-failed|enable|disable)( neo-[a-zA-Z0-9@._-]+)+$, \
    /usr/bin/systemctl ^enable --now( neo-[a-zA-Z0-9@._-]+)+$, \
    /usr/bin/tee ^/etc/systemd/system/neo-[a-zA-Z0-9@._-]+\.service$
%s ALL=(root) NOPASSWD: NEO_UNIT_CONTROL"""


def _sudo_rules(text: str) -> list[str]:
    """The rules in a sudoers file: no comments, one per line, single spaces."""
    text = re.sub(r"(?m)(^|\s)#(?!include|\d).*$", "", text)
    return [" ".join(ln.split()) for ln in text.replace("\\\n", " ").split("\n") if ln.strip()]


def retire_wide_unit_right(user: str, run: Callable = subprocess.run) -> list[str]:
    """Runs as root. Neo used to ship a sudoers file that let its own account write and
    start any neo-* unit, which is as good as root. Exactly that file is moved aside,
    under a name sudo skips. Another that gives the same is left alone. What to say."""
    wide, others, said = SUDOERS_DIR / "neo-units", [], []
    exact = False
    for p in (SUDOERS_DIR.with_name("sudoers"),
              *(sorted(SUDOERS_DIR.iterdir()) if SUDOERS_DIR.is_dir() else ())):
        if (p.parent == SUDOERS_DIR and ("." in p.name or p.name.endswith("~"))) or not p.is_file():
            continue            # sudo skips those names too
        rules = _sudo_rules(p.read_text(errors="replace"))
        if p == wide and not p.is_symlink() and rules == _sudo_rules(_WIDE_RULES % user):
            exact = True
            continue
        others += [p] if any("NEO_UNIT_CONTROL" in r for r in rules) else []
        if (p == wide and rules) or any(re.search(r"systemd/system/\S*neo-|/tee\b.*neo-", r) for r in rules):
            said.append(f"WARNING: {p} may let Neo's account become root of this server, and it is not the "
                        "file Neo shipped, so it was left alone. Look at it, and remove what you do not need: "
                        + (f"sudo rm {p}" if p == wide else f"sudo visudo -f {p}"))
    if not exact:
        return said
    left = f"WARNING: {wide} lets Neo's account become root of this server and is still there"
    if others:                  # visudo only warns about a name that is gone, and passes
        return said + [f"{left}: {others[0]} uses its NEO_UNIT_CONTROL. Change that first, then: sudo rm {wide}"]
    aside = SUDOERS_DIR / WIDE_ASIDE
    os.replace(wide, aside)
    try:
        r = run(["/usr/sbin/visudo", "-c"], capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        why = "" if r.returncode == 0 else f"visudo: {(r.stderr or r.stdout or '').strip()[:200]}"
    except (OSError, subprocess.SubprocessError) as e:
        why = f"{type(e).__name__}: {e}"
    if why:
        os.replace(aside, wide)
        return said + [f"{left}: it was put back, because sudo's own check failed without it ({why}). "
                       f"To remove it: sudo rm {wide}"]
    return said + [f"{wide} let Neo's account become root of this server. It was moved to {aside}, where sudo "
                   "does not read it. Neo can no longer install, start or stop service apps by itself; an "
                   "administrator does that with sudo."]


# ---------------------------------------------------------------------------
# system operations (injected so the state machine is unit-testable)
# ---------------------------------------------------------------------------

class SystemOps:
    """The side effects on the real box. Tests swap in a fake."""

    def __init__(self, layout: Layout, service_user: str = "neo"):
        self.layout = layout
        self.service_user = service_user

    def systemctl(self, *args: str) -> None:
        r = subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=240)
        if r.returncode != 0:
            raise UpdateError(f"systemctl {' '.join(args)}: {(r.stderr or r.stdout).strip()[:300]}")

    def watch_requests(self) -> None:
        """Keep neo-updater.path on: without it an approved change waits for
        the updater forever. Installs without a feed used to leave it off.
        neo-app-keys.path came with an update. Best effort; a unit root has
        masked stays masked."""
        for unit in ("neo-updater.path", "neo-app-keys.path"):
            if os.geteuid() == 0 and (SYSTEMD_DIR / unit).is_file():
                subprocess.run(["systemctl", "enable", "--now", unit],
                               capture_output=True, text=True, timeout=120)

    def secure_app_units(self) -> str:
        """Bring what an older Neo wrote for its service apps up to the signed
        release, with that release's own code. Only root can change it, so every
        scheduled run does. Two files: app_cred_unit.py (root read the app's stored
        credential from Neo's own folder, following links, or started while a restore
        is half done; an app that runs is not restarted) and app_units_upgrade.py (the address check of an app's way out).
        Returns what could not be done, "" when nothing is left."""
        if os.geteuid() != 0 or not SYSTEMD_DIR.is_dir():
            return ""
        wrong = []
        for name, args in (("app_cred_unit.py", [str(SYSTEMD_DIR), self.service_user,
                                                 str(restore_note(self.layout.root))]),
                           ("app_units_upgrade.py", [str(SYSTEMD_DIR), NGINX_APPS])):
            tool = self.layout.vendor / "neo" / "domain" / name
            if not tool.is_file():              # an older release
                continue
            try:
                r = subprocess.run([sys.executable, "-I", str(tool), *args],
                                   capture_output=True, text=True, timeout=600, cwd="/")
                if r.stderr.strip() or r.returncode != 0:
                    said = r.stderr.strip()
                    if len(said) > 700:         # the first lines name the units, the last the end
                        said = f"{said[:350]}\n... {len(said.splitlines())} lines ...\n{said[-300:]}"
                    wrong.append(said or f"{name} gave {r.returncode}")
                if name == "app_cred_unit.py":
                    # Asked of systemd too: an earlier run may have stopped before the reload.
                    stale = subprocess.run(
                        ["systemctl", "show", "-p", "NeedDaemonReload", "--value",
                         "neo-app-*.service"], capture_output=True, text=True, timeout=60)
                    if r.stdout.strip() or "yes" in stale.stdout.split():
                        self.systemctl("daemon-reload")
            except (OSError, subprocess.SubprocessError, UpdateError) as e:
                wrong.append(f"{name}: {e}")
        if wrong:
            print("apps: " + "\n".join(wrong), file=sys.stderr)
        return "\n".join(wrong)

    def stop_private_network_apps(self) -> None:
        """An app with a private network, installed by an older Neo: root starts it
        with a file Neo's account can change. This version starts none, so one that
        still runs is stopped and switched off. Its unit files, record and data stay."""
        if os.geteuid() != 0 or not SYSTEMD_DIR.is_dir():
            return
        for f in sorted(SYSTEMD_DIR.glob("neo-app-*.service")):
            m = re.fullmatch(r"neo-app-([a-z][a-z0-9_]{1,40})\.service", f.name)
            try:
                if not m or f.is_symlink() or NET_LAUNCHER not in f.read_text(errors="replace"):
                    continue
            except OSError as e:
                print(f"{f.name}: {e}", file=sys.stderr)
                continue
            units = [u for u in (f.name, *(f"{f.stem}-{x}.service" for x in ("netrelay", "egress")))
                     if (SYSTEMD_DIR / u).is_file()]
            on = []
            for u in units:
                r = subprocess.run(["systemctl", "show", "-p", "ActiveState", "-p", "UnitFileState", u],
                                   capture_output=True, text=True, timeout=60)
                got = dict(ln.split("=", 1) for ln in r.stdout.splitlines() if "=" in ln)
                if (got.get("ActiveState", "active") not in ("inactive", "failed")
                        or got.get("UnitFileState", "enabled").startswith("enabled")):
                    on.append(u)
            if not on:
                continue
            try:
                self.systemctl("disable", "--now", *on)
            except (OSError, subprocess.SubprocessError, UpdateError) as e:
                print(f"The app {m[1]} has a private network, which is not safe in this version, and could "
                      f"not be switched off ({e}). Run: sudo systemctl disable --now {' '.join(on)}", file=sys.stderr)
                continue
            print(f"The app {m[1]} was stopped and switched off: apps with a private network are off in "
                  "this version. Its record and data are kept.", file=sys.stderr)

    def check_wide_unit_right(self) -> None:
        if os.geteuid() == 0:
            for line in retire_wide_unit_right(self.service_user):
                print(line, file=sys.stderr)

    def stop_units(self) -> None:
        # neo-sessions drains its own streaming turns on SIGTERM (up to
        # its drain timeout) and leaves the rest in inflight_turns for
        # the next worker to resume — stop it first, then the web app.
        for u in self.optional_services():
            subprocess.run(["systemctl", "stop", f"{u}.service"],
                           capture_output=True, text=True, timeout=240)
        for u in reversed(UNITS):
            self.systemctl("stop", f"{u}.service")

    @staticmethod
    def optional_services() -> list[str]:
        return [u for u in OPTIONAL_SERVICES if (SYSTEMD_DIR / f"{u}.service").exists()]

    def render_units(self, release: Path) -> list[str]:
        """Root only: re-render the unit templates (+ daemon-reload)."""
        if os.geteuid() != 0 or not SYSTEMD_DIR.is_dir():
            return []
        changed = render_units(release, self.layout, self.service_user)
        if changed:
            self.systemctl("daemon-reload")
        if render_setup(release, self.layout, self.service_user):
            changed.append("neo-setup")
        if refresh_app_launcher(release):
            changed.append("neo-app-launcher")
        changed += secure_turns(release, self.layout, self.service_user)
        if refresh_turn_stop(release):
            changed.append("neo-turn-stop")
        return changed

    def start_units(self) -> None:
        for u in UNITS:
            # A release that crash-loops trips StartLimitBurst; until the
            # failed state is cleared systemd refuses every start — including
            # the ROLLBACK's (proven on the test droplet).
            subprocess.run(["systemctl", "reset-failed", f"{u}.service"],
                           capture_output=True, text=True, timeout=60)
            self.systemctl("start", f"{u}.service")
        for u in self.optional_services():  # best effort, never health-gated
            if subprocess.run(["systemctl", "is-enabled", "--quiet", f"{u}.service"],
                              capture_output=True, text=True, timeout=60).returncode == 0:
                subprocess.run(["systemctl", "start", f"{u}.service"],
                               capture_output=True, text=True, timeout=240)

    def unit_gave_up(self) -> Optional[str]:
        """A unit systemd has stopped restarting (failed / start-limit-hit):
        waiting longer for /healthz cannot help."""
        for u in UNITS:
            r = subprocess.run(["systemctl", "is-failed", f"{u}.service"],
                               capture_output=True, text=True)
            if r.stdout.strip() == "failed":
                return u
        return None

    def inflight_turns(self) -> Optional[int]:
        try:
            return int(_db_row(self.layout, "SELECT COUNT(*) FROM inflight_turns")[0])
        except sqlite3.Error:
            return 0  # no table yet = nothing in flight

    def health(self, timeout: int = HEALTH_TIMEOUT) -> tuple[bool, str]:
        """/healthz ok, then smoke: units active, the release's SPA present AND
        served. A started process is not a working Neo."""
        deadline = time.monotonic() + timeout
        last = "no response"
        ok = False
        while time.monotonic() < deadline:
            try:
                body = json.loads(_ask(HEALTH_URL)[1] or b"{}")
                if body.get("ok"):
                    ok, last = True, json.dumps(body)[:300]
                    break
                last = json.dumps(body)[:300]
            except Exception as e:  # noqa: BLE001 — not up yet is the common case
                last = f"{type(e).__name__}: {str(e)[:160]}"
            gave_up = self.unit_gave_up()
            if gave_up:
                return False, f"{gave_up} failed (it kept stopping): {last}"
            time.sleep(3)
        if not ok:
            return False, f"/healthz not ok after {timeout}s: {last}"
        time.sleep(_env_number("NEO_SMOKE_SETTLE_SECS", 8, float))
        for u in UNITS:
            r = subprocess.run(["systemctl", "is-active", f"{u}.service"],
                               capture_output=True, text=True)
            if r.stdout.strip() != "active":
                return False, f"smoke: {u} is {r.stdout.strip()!r} after healthz passed"
        # Every release ships its web UI. A release without web/dist used to
        # skip this check and pass as healthy: an install with NO web app
        # (self-host review). Missing is a failure, not a skip.
        rel = self.layout.current_release()
        if rel is None or not (rel / "web" / "dist" / "index.html").is_file():
            return False, "smoke: the release has no web UI (web/dist/index.html is missing)"
        try:
            code = _ask(SPA_URL)[0]
            if code != 200:
                return False, f"smoke: SPA {SPA_URL} -> {code}"
        except Exception as e:  # noqa: BLE001
            return False, f"smoke: SPA {SPA_URL} -> {type(e).__name__}: {str(e)[:120]}"
        try:
            body = json.loads(_ask(HEALTH_URL)[1] or b"{}")
            if not body.get("ok"):
                return False, f"smoke: /healthz regressed: {json.dumps(body)[:200]}"
        except Exception as e:  # noqa: BLE001
            return False, f"smoke: /healthz regressed: {type(e).__name__}"
        return True, last

    def run_migrations(self, release: Path, manifest: dict) -> list[str]:
        """Manifest "migrations": list of release-relative python scripts
        (or {"id","script"}). Each runs ONCE per instance, in order, as the
        service user, with the instance env, against the stopped services."""
        applied_f = self.layout.data / MIGRATIONS_APPLIED
        try:
            applied = {m for m in json.loads(read_plain(applied_f)) if isinstance(m, str)}
        except (OSError, ValueError, TypeError, RecursionError):
            applied = set()
        if applied_f.is_dir() and not applied_f.is_symlink():   # it could not be written after the first one
            os.replace(applied_f, applied_f.with_name(f"{applied_f.name}.{time.time_ns()}"))
        ran = []
        py = release / ".venv" / "bin" / "python"
        env = self._user_env()
        env["NEO_HOME"] = str(release)
        env["NEO_DATA"] = str(self.layout.data)
        for m in manifest.get("migrations") or []:
            mid, script = (m.get("id") or m.get("script"), m.get("script")) if isinstance(m, dict) else (m, m)
            if not script or mid in applied:
                continue
            sp = release / script
            if not sp.is_file():
                raise UpdateError(f"migration {mid}: {script} not in release")
            cmd = [str(py if py.exists() else sys.executable), str(sp)]
            if os.geteuid() == 0:
                cmd = ["runuser", "-u", self.service_user, "--"] + cmd
            # A new session: started from a terminal, it cannot type into root's shell.
            r = subprocess.run(cmd, cwd=str(release), env=env, capture_output=True,
                               stdin=subprocess.DEVNULL, start_new_session=True,
                               text=True, timeout=1800)
            if r.returncode != 0:
                raise UpdateError(f"migration {mid} failed: {(r.stderr or r.stdout)[-300:]}")
            applied.add(mid)
            ran.append(mid)
            write_in_data(applied_f, json.dumps(sorted(applied)))
        return ran

    def _user_env(self) -> dict:
        import pwd
        env = {**bare_env(), **read_env_file(self.layout.env_file)}
        if os.geteuid() == 0:
            env.update(HOME=pwd.getpwnam(self.service_user).pw_dir, USER=self.service_user,
                       LOGNAME=self.service_user)
        return env

    def as_service_user(self, cmd: list[str], *, timeout: int, **kw) -> subprocess.CompletedProcess:
        """Run CMD as the service user (never as root)."""
        env = {**self._user_env(), "NEO_DATA": str(self.layout.data), "NEO_HOME": str(self.layout.current),
               "NEO_ENV_FILE": str(self.layout.env_file)}
        if os.geteuid() == 0:
            cmd = ["runuser", "-u", self.service_user, "--", *cmd]
        kw.setdefault("start_new_session", True)
        if "input" not in kw:
            kw.setdefault("stdin", subprocess.DEVNULL)   # never root's terminal
        return subprocess.run(cmd, cwd="/", env=env, timeout=timeout, **kw)

    def localmods(self, tree: Path, *args: str, timeout: int = 1800) -> dict:
        """One neo_localmods.py command from the signed TREE -> its JSON."""
        tool = tree / "tools" / "neo_localmods.py"
        r = self.as_service_user(["/usr/bin/python3", str(tool), *args, "--json"],
                                 timeout=timeout, capture_output=True, text=True)
        try:
            out = json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            out = {"ok": False, "error": (r.stderr or r.stdout)[-300:]}
        if r.returncode != 0 and out.get("ok"):
            out["ok"] = False
        return out

    def localmods_replay(self, release: Path) -> dict:
        if not (release / "tools" / "neo_localmods.py").is_file():
            # Installing the release as shipped here would drop the changes.
            return {"ok": False, "mods": [], "error": "the release cannot carry local changes"}
        return self.localmods(release, "replay", "--release-dir", str(release), "--allowed")

    def localmods_accept(self, release: Path, version: str) -> dict:
        return self.localmods(release, "accept", "--version", version)

    def localmods_export(self, base: Path, version: str, head: str, out: Path) -> None:
        """The changes commit HEAD makes to release VERSION, as a tar in OUT.
        Written through a file only root can open, read back by compose_local."""
        with open(out, "xb") as f:
            r = self.as_service_user(
                ["/usr/bin/python3", str(base / "tools" / "neo_localmods.py"), "export",
                 "--version", version, "--head", head],
                timeout=3000, stdout=f, stderr=subprocess.PIPE)
        if r.returncode != 0:
            raise UpdateError((r.stderr or b"").decode("utf-8", "replace").strip()[-600:]
                              or "the local change could not be read")

    def localmods_made_of(self, base: Path, version: str, head: str) -> list[str]:
        """The commits HEAD merges on top of what runs now; refuses anything else."""
        r = self.localmods(base, "made-of", "--version", version, "--head", head, timeout=600)
        if r.get("ok") is not True or not isinstance(r.get("commits"), list):
            raise UpdateError(str(r.get("error") or "the change could not be compared with its approval"))
        return [str(c) for c in r["commits"]]

    def finish_local(self, result: dict) -> None:
        """Hand the outcome to the promotion engine, as the service user: it
        settles the approval, moves the ``local`` branch and tells people."""
        cur = self.layout.current_release()
        r = self.as_service_user(
            [str(cur / ".venv" / "bin" / "python"), str(cur / "tools" / "neo_promote.py"),
             "--finish-local", json.dumps(result)],
            timeout=600, capture_output=True, text=True)
        if r.returncode != 0:
            raise UpdateError(f"finish: {(r.stderr or r.stdout).strip()[-300:]}")


# ---------------------------------------------------------------------------
# the state machine
# ---------------------------------------------------------------------------

def flip(layout: Layout, release: Path, link: Optional[Path] = None) -> None:
    """Point ``current`` (or LINK) at RELEASE, atomically."""
    link = link or layout.current
    tmp = layout.root / f".{link.name}-{os.getpid()}"
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    os.symlink(release, tmp)
    os.replace(tmp, link)


def install_self(layout: Layout, release: Path) -> None:
    """The units run <prefix>/bin/neo_update.py, refreshed only from a release
    that came up HEALTHY: a release that breaks its own updater can never be
    the one that has to roll itself back."""
    src = release / "neo" / "install" / "neo_update.py"
    if not src.is_file():
        return
    layout.bin.mkdir(parents=True, exist_ok=True)
    tmp = layout.bin / ".neo_update.py.tmp"
    shutil.copy2(src, tmp)
    os.chmod(tmp, 0o755)
    os.replace(tmp, layout.bin / "neo_update.py")


def _process_refs(d: Path) -> tuple[list[bytes], list[bytes], Optional[str]]:
    """Every place the process at /proc/<pid> D names files: (paths and texts,
    its mounts, why some could not be read). What vanished is not in use."""
    why: list[str] = []

    def get(what: str, read: Callable[[str], Any], empty: Any) -> Any:
        try:
            return read(str(d / what))
        except OSError as e:
            if e.errno not in (errno.ENOENT, errno.ESRCH):
                why.append(f"{what}: {os.strerror(e.errno or 0)}")
            return empty

    def link(path: str) -> bytes:
        return os.fsencode(os.readlink(path))

    def content(path: str) -> bytes:
        with open(path, "rb") as f:
            return f.read()

    cwd = get("cwd", link, b"")
    cmdline = get("cmdline", content, b"")
    texts = [cwd, cmdline, get("exe", link, b""), get("root", link, b""),
             get("environ", content, b""), get("maps", content, b"")]
    texts += [get(f"fd/{n}", link, b"") for n in get("fd", os.listdir, [])]
    texts += [os.path.normpath(os.path.join(cwd, a)) for a in cmdline.split(b"\0")
              if b"/" in a and not a.startswith(b"/")]
    # A sandboxed service sees a release only through its private mounts.
    mounts = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8) & 255]),
                    get("mountinfo", content, b""))
    return texts, [mounts], "; ".join(why) or None


def _named_in(dirs: tuple[Path, ...], on_disk: bool = False) -> re.Pattern:
    """Matches <one of DIRS>/<name>, by the path given and the real one; with
    ON_DISK also by the path inside its own file system, as mounts show it."""
    pre = set()
    for d in dirs:
        real = os.path.realpath(d)
        pre |= {str(d), real}
        if on_disk:
            top = real
            while not os.path.ismount(top):
                top = os.path.dirname(top)
            pre.add("" if real == top else "/" + os.path.relpath(real, top))
    return re.compile(b"(?:" + b"|".join(re.escape(os.fsencode(p)) for p in sorted(pre))
                      + rb")/+([0-9A-Za-z.+_-]+)")


def _usage(layout: Layout) -> tuple[dict[str, set[int]], Optional[str]]:
    """({release or venv name: pids of the live processes that use it}, why
    that may be incomplete). Reads command lines and environments, so nothing
    but names on disk and process ids may leave this function."""
    used: dict[str, set[int]] = {}
    unread: dict[str, list[int]] = {}
    dirs = (layout.releases, layout.venvs)
    names = {p.name for d in dirs if d.exists() for p in d.iterdir()}
    try:
        in_text, in_mounts = _named_in(dirs), _named_in(dirs, on_disk=True)
        pids = sorted(int(n) for n in os.listdir(PROC) if n.isdigit())
        if 1 not in pids:
            return {}, f"{PROC} does not show every process"
        for pid in pids:
            texts, mounts, why = _process_refs(PROC / str(pid))
            if why:
                unread.setdefault(why, []).append(pid)
            for pat, blobs in ((in_text, texts), (in_mounts, mounts)):
                for name in {n for b in blobs for n in pat.findall(b)}:
                    n = os.fsdecode(name)
                    # "... in releases/<ver>." names <ver>; <ver>1 is another release
                    n = n if n in names else n.rstrip(".+_-")
                    if n in names:
                        used.setdefault(n, set()).add(pid)
    except Exception as e:  # noqa: BLE001 — never fails an update; the text may hold private data
        return used, f"reading {PROC} failed: {type(e).__name__}"
    return used, "; ".join(f"process {_pids(p, 5)}: {w}" for w, p in unread.items()) or None


def _held(name: str, usage: tuple[dict[str, set[int]], Optional[str]]) -> Optional[str]:
    """Why the release or venv NAME may not be deleted, going by _usage()."""
    used, unknown = usage
    if used.get(name):
        return f"in use by process {_pids(used[name])}"
    return f"cannot tell whether a process uses it ({unknown})" if unknown else None


def _pids(pids, most: Optional[int] = None) -> str:
    pids = sorted(pids)
    more = f" and {len(pids) - most} more" if most and len(pids) > most else ""
    return ", ".join(str(p) for p in pids[:most]) + more


def _say(msg: str) -> None:
    print(f"[neo-update {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _desktop_release(layout: Layout, cur: Optional[Path], rels: list) -> Optional[Path]:
    """The older release whose desktop apps people still get. A release that
    only lists its apps downloads them later (neo/core/desktop_files.py);
    until its update files are all there, the last full set stays."""
    rel = "neo/web/static/desktop"

    def listed(r: Path) -> bool:
        return (r / rel / "downloads.json").is_file()

    def full(r: Path) -> bool:
        if not listed(r):
            return any((r / rel).glob("*.tgz"))
        try:
            files = json.loads((r / rel / "downloads.json").read_text())["files"]
            need = [e for n, e in files.items() if re.match(r"(Neo|Echo)-\d.*\.tgz$", n)]
            return bool(need) and all(
                (layout.data / "desktop-files" / e["sha256"]).lstat().st_size == e["size"]
                for e in need)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return False

    if cur is None or not listed(cur) or full(cur) \
            or (layout.data / "static/desktop/manifest.json").is_file():
        return None
    return next((r for r in rels if r != cur and full(r)), None)


def prune(layout: Layout, keep: int = KEEP_RELEASES, protect: tuple = ()) -> list[str]:
    """Delete old releases, unlinked venvs and old snapshots. One a live
    process uses stays (long background jobs outlive several updates), and so
    does one whose use cannot be told; a later update deletes it."""
    removed = []
    usage: list = []  # read once, and only when something is about to go

    def held(name: str) -> Optional[str]:
        if not usage:
            usage.append(_usage(layout))
        return _held(name, usage[0])

    cur = layout.current_release()
    rels = [p for p in layout.releases.iterdir()
            if p.is_dir() and not p.name.startswith(".")] if layout.releases.exists() else []
    rels.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    keepset = {cur} | {Path(p) for p in protect} | set(rels[:keep])
    keepset.add(layout.held_release())
    keepset.add(_desktop_release(layout, cur, rels))
    # A release with local changes needs the signed one it was built from.
    for p in list(keepset):
        if p is not None:
            with contextlib.suppress(UpdateError):
                keepset.add(layout.base_release(p))
    for p in [r for r in rels if r not in keepset]:
        why = held(p.name)
        if why:
            _say(f"keeping release {p.name}: {why}")
            keepset.add(p)
            with contextlib.suppress(UpdateError):
                keepset.add(layout.base_release(p))
    for p in rels:
        if p not in keepset and len([r for r in rels if r.exists()]) > keep:
            shutil.rmtree(p, ignore_errors=True)
            removed.append(p.name)
    left = [r.name for r in rels if r in keepset]
    if len(left) > keep:
        free = shutil.disk_usage(layout.releases).free / 1e9
        _say(f"{len(left)} releases on disk, more than the usual {keep}: {', '.join(left)} "
             f"({free:.1f} GB free). A later update deletes those nothing needs any more")
    # venvs nobody links to any more
    live = set()
    for p in layout.releases.iterdir() if layout.releases.exists() else []:
        for rel in VENV_LINKS:
            lk = p / rel
            if lk.is_symlink():
                live.add(Path(os.readlink(lk)).name)
    if layout.venvs.exists():
        for v in layout.venvs.iterdir():
            if v.is_dir() and v.name not in live and v.name != "updater":
                why = held(v.name)
                if why:
                    _say(f"keeping packages {v.name}: {why}")
                    continue
                shutil.rmtree(v, ignore_errors=True)
                removed.append(f"venv:{v.name}")
    removed += _prune_snapshots(layout.snapshots, KEEP_SNAPSHOTS, link_ok=True)
    # The older ones sit in the service user's folder. They fill what room is
    # left and never push out one of root's.
    room = KEEP_SNAPSHOTS - (len(os.listdir(layout.snapshots)) if layout.snapshots.is_dir() else 0)
    removed += _prune_snapshots(layout.old_snapshots, max(0, room))
    return removed


def _prune_snapshots(folder: Path, keep: int, link_ok: bool = False) -> list[str]:
    try:  # an open folder stays that folder, even when its name becomes a link
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | (0 if link_ok else os.O_NOFOLLOW))
    except OSError:
        return []
    try:
        names = sorted((n for n in os.listdir(fd) if _SNAPSHOT_NAME.match(n)), reverse=True)[keep:]
        for n in names:
            shutil.rmtree(f"/proc/self/fd/{fd}/{n}", ignore_errors=True)
    finally:
        os.close(fd)
    return [f"snapshot:{n}" for n in names]


RESTORE_CUT_OFF = ("A restore of Neo's data was cut off, so the data is only partly there and Neo does not start or "
                   "update. Run the same restore command again until it finishes.")


def restore_note(root: Path) -> Path:
    """There from the first change of a restore to its end. neo_restore.py writes it, and
    the units of Neo do not start while it is there (AssertPathExists)."""
    return Path(root) / "restore-not-finished.json"


class Updater:
    def __init__(self, layout: Optional[Layout] = None, ops: Optional[SystemOps] = None,
                 log: Callable[[str], None] = None, service_user: Optional[str] = None,
                 voice: Optional[bool] = None):
        self.layout = layout or Layout()
        service_user = (service_user or os.environ.get("NEO_USER")
                        or read_env_file(self.layout.env_file).get("NEO_USER") or "neo")
        self.voice = voice
        self.ops = ops or SystemOps(self.layout, service_user)
        self.status = Status(self.layout)
        self.service_user = service_user
        self.waits = False       # the journal is kept: the next run has to try again
        self.undo_waits = ""     # ... because the data may still need its backup: what to do
        self.no_feed = False
        self._log = log or (lambda m: print(f"[neo-update {time.strftime('%H:%M:%S')}] {m}",
                                            flush=True))

    def log(self, msg: str) -> None:
        self._log(msg)

    @contextlib.contextmanager
    def lock(self):
        self.layout.data.mkdir(parents=True, exist_ok=True)
        self.layout.root.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.layout.lock_file, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Busy("another update is already running")
            yield
        finally:
            os.close(fd)

    def _refuse_half_restored(self) -> None:
        """With the lock held or not: a restore holds it too while it runs."""
        note = restore_note(self.layout.root)
        if os.path.lexists(note):
            raise UpdateError(f"{RESTORE_CUT_OFF} The command is in {note}, which goes away by itself then",
                              kind="half-restored")

    # -- crash journal ------------------------------------------------------
    # Written before the box is touched and advanced at each point of no
    # return; cleared when the update or its rollback finished. If the updater
    # dies in between (power loss, OOM, a kill), the next run finds it and
    # finishes the job.

    def _journal(self, stage: str, **fields: Any) -> None:
        p = self.layout.journal_file
        cur: dict = {}
        with contextlib.suppress(OSError, ValueError):
            cur = json.loads(p.read_text())
        cur.update(fields, stage=stage, at=now_iso(), pid=os.getpid())
        # Recovery after a power cut trusts the journal: what it tells of (the
        # release, the backup, the web app) has to be on disk before it is.
        os.sync()
        tmp = p.with_suffix(".tmp")
        with open(tmp, "w") as f:
            f.write(json.dumps(cur))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
        self._journal_folder_sync()  # the new name too, not only what is in the file

    def _journal_folder_sync(self) -> None:
        fd = os.open(self.layout.journal_file.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _journal_clear(self) -> None:
        os.sync()   # what the note guards is on disk before the note goes
        with contextlib.suppress(FileNotFoundError):
            self.layout.journal_file.unlink()
            with contextlib.suppress(OSError):  # it is gone; only a power cut could bring it back
                self._journal_folder_sync()

    def _own_release(self, path: Any) -> Optional[Path]:
        """PATH when it is a release directly under releases/, else None."""
        p = Path(path) if isinstance(path, str) and path else None
        if p is None or p.parent.resolve() != self.layout.releases.resolve() or not p.is_dir() or p.is_symlink():
            return None
        return p

    def recover_interrupted(self) -> dict:
        """Finish or undo an update that died part way, and settle the
        approval when it was a local change. No-op without a journal. Never
        installs anything new."""
        L = self.layout
        self.waits, self.undo_waits = False, ""
        if not L.journal_file.exists():
            return {"ok": True, "action": "none"}
        with self.lock():
            self._refuse_half_restored()
            try:
                j = json.loads(L.journal_file.read_text())
                assert isinstance(j, dict)
            except FileNotFoundError:
                return {"ok": True, "action": "none"}
            except (OSError, ValueError, AssertionError):
                self._journal_clear()  # unreadable: nothing safe can be inferred from it
                return {"ok": True, "action": "none"}
            self.log(f"interrupted update found (stage {j.get('stage')}): recovering")
            local = j.get("local") if isinstance(j.get("local"), dict) else None
            for d in L.releases.glob(".*"):  # half-built trees of the dead run
                if d.is_dir() and not d.is_symlink():
                    shutil.rmtree(d, ignore_errors=True)
            try:
                res = self._recover(j)
            except Exception as e:  # noqa: BLE001 — the rollback was unhealthy too
                res = {"ok": False, "action": "recovered", "error": str(e), "needs_person": True,
                       "message": "An update was interrupted and Neo did not come back healthy "
                                  f"({one_line(str(e), 600)}). A person needs to look at this server."}
                self.status.end_install("failed", error=str(e))
                self.status.state("failed", error=str(e))
            self.status.write(last_message=res["message"])
            if local is None:
                if not self.waits:
                    self._journal_clear()
            else:
                out = {**local, **{k: v for k, v in res.items() if k != "action"},
                       "action": "apply-local", "finished_at": now_iso()}
                if not out["ok"]:
                    out.setdefault("error", res["message"])
                if not self.waits:
                    try:
                        self._journal("done", result=out, local=local)
                    except OSError:  # a full disk: it is over, so it must not be done again
                        self._journal_clear()
        if local is not None:
            self._settle_local(out)
        return res

    def _recover(self, j: dict) -> dict:
        L, st, stage = self.layout, self.status, j.get("stage")
        prev, target = self._own_release(j.get("prev")), self._own_release(j.get("target"))
        prev_ver, ver = j.get("prev_ver"), j.get("ver") or "the new version"
        snap = Path(j["snap"]) if j.get("snap") else None
        what = "A local change" if j.get("local") else f"An update to {L.shown(ver)}"
        done = {"action": "recovered", "version": ver}
        if stage == "done":      # only telling the app was left
            r = j.get("result") if isinstance(j.get("result"), dict) else {"ok": False}
            return {**r, **done, "version": r.get("version") or ver,
                    "message": r.get("message") or user_message(r, current=L.current_version(), shown=L.shown)}
        err = f"{what[0].lower()}{what[1:]} was interrupted"
        if stage == "requested":  # still preparing: the running Neo was not touched
            st.end_install("failed", error=err)
            st.state("idle", error=err)
            return {**done, "ok": False, "error": err, "running": prev_ver,
                    "message": f"{what} was interrupted before anything changed. "
                               f"{still_running(prev_ver, L.shown)}"}
        if prev is None:
            raise UpdateError("the previous release is missing")
        cur = L.current_release()
        if stage == "restored" and cur == prev:
            # Undone, only the check was left. What people did since then stays:
            # the backup is not put back a second time.
            pages = self._activate_undone(prev, prev_ver)
            self.ops.start_units()
            ok, detail = self.ops.health()
            if not ok:
                raise UpdateError(detail)
            st.end_install("rolled_back", to_version=ver, error=err, rolled_back_to=prev_ver)
            st.state("idle", error=err)
            st.record(ver, "rolled_back", rolled_back=True, error=err)
            return {**done, "ok": False, "rolled_back": True, "error": err, "running": prev_ver,
                    "message": f"{what} was interrupted while it was being undone. "
                               f"Neo was started again on {prev_ver}.{pages}"}
        if j.get("undo_waits") and self.ops.health(timeout=5)[0]:
            # Started since (a reboot does): what people wrote is not replaced with the backup.
            if target is not None and cur == target:  # never switched back, and healthy now
                self._switched(target, prev, prev_ver, ver)
                st.end_install("success", to_version=ver)
                return {**done, "ok": True, "previous": prev_ver,
                        "message": f"{what} could not be undone, but Neo is healthy on {ver} now, so it was kept."}
            run = L.current_version()
            msg = (f"{what} was being undone when Neo was started again, on {run}, so the backup from before it "
                   f"({snap}) was not put back over your data. A person needs to look at your data.")
            st.end_install("failed", error=msg)
            st.state("idle", error=msg)
            st.record(ver, "failed", error=msg)  # stays in the history when a later update works
            return {**done, "ok": False, "needs_person": True, "error": msg, "running": run, "message": msg}
        if stage != "rolling_back" and cur == prev and (snap is None or not j.get("migrates")):
            # Stopped, but neither the code nor the data changed yet.
            self.waits = True  # nothing changed, so trying again is always safe
            self.ops.start_units()
            ok, detail = self.ops.health()
            if not ok:
                raise UpdateError(detail)
            self.waits = False
            st.end_install("failed", error=err, rolled_back_to=prev_ver)
            st.state("idle", error=err)
            return {**done, "ok": False, "error": err, "running": prev_ver,
                    "message": f"{what} was interrupted before anything changed. "
                               f"Neo was started again on {prev_ver}."}
        if stage != "rolling_back" and target is not None and cur == target:
            # Died after the switch: if the new release is healthy, keep it.
            try:
                if stage != "activated":
                    self.ops.stop_units()
                    self._activate(target)
                self.ops.start_units()
                ok, detail = self.ops.health()
            except Exception as e:  # noqa: BLE001
                ok, detail = False, f"{type(e).__name__}: {e}"
            if ok:
                self._switched(target, prev, prev_ver, ver)
                st.end_install("success", to_version=ver)
                return {**done, "ok": True, "previous": prev_ver, "health": detail,
                        "message": f"{what} was interrupted after the switch. "
                                   f"Neo is healthy on {ver}, so it was kept."}
            err = f"{err} and the new release is not healthy ({detail})"
        if snap is None:
            raise UpdateError("the database snapshot is missing")
        res = self._rollback(prev, prev_ver, snap, ver, err)
        st.end_install("rolled_back", to_version=ver, error=err, rolled_back_to=prev_ver)
        data = data_text(res.get("data_left"))
        return {**res, **done, "message": f"{what} was interrupted. Neo went back to {prev_ver} "
                                          f"and {data}.{res.get('pages') or ''}"}

    def _settle_local(self, out: dict) -> None:
        """Tell the app how a local change ended; the journal goes only after."""
        self.status.write(local_change=out)
        told = self.status.wrote
        if self.undo_waits and self._journal_of(out):
            return  # the backup would put the approval back too: settled after it
        try:
            self.ops.finish_local(out)
            told = True
        except Exception as e:  # noqa: BLE001 — local_change above still tells the app
            self.log(f"finish_local: {type(e).__name__}: {e}")
        if not told:  # the next run tells it
            return
        if self._journal_of(out).get("stage") in ("done", "requested"):
            with contextlib.suppress(OSError):
                self._journal_clear()
            return
        with contextlib.suppress(OSError, Busy), self.lock():
            j = self._journal_of(out)
            if j:  # Neo still has to be started; this change is settled
                self._journal(j["stage"], local=None)

    def _journal_of(self, out: dict) -> dict:
        """The journal when it is this change's: another updater may be running by now."""
        with contextlib.suppress(OSError, ValueError, AttributeError):
            j = json.loads(self.layout.journal_file.read_text())
            if out.get("approval_id") is not None and (j.get("local") or {}).get("approval_id") == out["approval_id"]:
                return j
        return {}

    def _journal_new(self) -> None:
        """Before a new switch: a note of one that is over must not mix with its own."""
        with contextlib.suppress(OSError, ValueError, AttributeError):
            if json.loads(self.layout.journal_file.read_text()).get("stage") == "done":
                self._journal_clear()

    def _refuse_undo_waits(self) -> None:
        """Another update now would lose the only note of the backup to put back."""
        if self.undo_waits:
            raise UpdateError(f"an earlier update is not undone yet. {self.undo_waits}", kind="unhealthy")

    def _undo_hint(self, snap: Path, why: str) -> str:
        L = self.layout
        return (f"Neo is stopped and must not be started before that is finished ({one_line(why, 160)}): "
                f"put the cause right, often a full disk, then run sudo python3 {L.root}/bin/neo_update.py "
                f"--recover (if you put the backup {snap} back by hand instead, delete {L.journal_file})")

    # -- install one verified artifact --------------------------------------

    def ensure_vendor(self) -> None:
        """<prefix>/vendor -> the signed release root runs code from. The
        updater before this one did not make it, so make it when missing."""
        base = self.layout.vendor_release()
        if base is not None and base.is_dir() and not self.layout.vendor.is_symlink():
            flip(self.layout, base, self.layout.vendor)

    def install_artifact(self, tarball: Path, sig: Path, *, expect_sha256: Optional[str] = None,
                         first_install: bool = False, venvs: bool = True,
                         allow_downgrade: bool = False) -> dict:
        if not first_install:
            self.recover_interrupted()  # never start on top of a half-finished one
            self._refuse_undo_waits()
        with self.lock():
            self._refuse_half_restored()
            L, st = self.layout, self.status
            if not first_install:
                self._journal_new()
            st.begin_install(
                from_version=L.current_version(),
                with_mods=(not first_install) and bool(org_setting(L, "allow_neo_mods", False)))
            try:
                with private_copy(tarball, sig, L) as (tar_, sig_):
                    res = self._install(tar_, sig_, expect_sha256=expect_sha256,
                                        first_install=first_install, venvs=venvs,
                                        allow_downgrade=allow_downgrade)
            except Paused as e:
                st.end_install("paused", error=str(e))
                raise
            except Exception as e:  # noqa: BLE001 — record, then re-raise unchanged
                st.end_install("failed", error=str(e) if isinstance(e, UpdateError)
                               else f"{type(e).__name__}: {e}")
                raise
            if res.get("ok"):
                st.end_install("success", to_version=res.get("version"))
            else:
                st.end_install("rolled_back" if res.get("rolled_back") else "failed",
                               to_version=res.get("version"), error=res.get("error"),
                               rolled_back_to=res.get("running"))
            res.setdefault("message", user_message(res, current=L.current_version(), shown=L.shown))
            st.write(last_message=res["message"])
            return res

    def _install(self, tarball: Path, sig: Path, *, expect_sha256, first_install, venvs,
                 allow_downgrade: bool = False) -> dict:
        L, st = self.layout, self.status
        prev = L.current_release()
        prev_ver = L.current_version()
        if prev is None and not first_install:
            raise UpdateError("no current release; use --first-install")
        st.state("verifying", error=None, paused_reason=None)
        self.log(f"verify {tarball.name} against {L.pubkey}")
        digest = verify_artifact(tarball, sig, L.pubkey, expect_sha256)
        self.log(f"signature OK (sha256 {digest[:16]}…)")

        st.state("unpacking")
        ver = ""

        def check(man: dict) -> None:
            nonlocal ver
            ver = str(man["version"])
            st.begin_install(from_version=prev_ver, to_version=ver)  # fills in the target
            if not prev_ver or first_install:
                return
            if not allow_downgrade and version_key(ver)[0] < version_key(prev_ver)[0]:
                # A validly signed OLD release is still a known-vulnerable one; the
                # feed pointer's claimed version is not bound to what it serves.
                raise UpdateError(f"refusing downgrade: artifact is {ver}, running {prev_ver}",
                                  kind="downgrade")
            mu = man.get("min_upgrade_from")
            if mu and version_key(prev_ver) < version_key(str(mu)):
                raise UpdateError(f"{ver} requires upgrading from >= {mu}; running {prev_ver}",
                                  kind="min-upgrade")

        try:
            release, manifest = unpack(tarball, L, check)
        except UpdateError as e:
            # The last try paused on this very version: that is still what a
            # person has to act on, not only that something uses its folder.
            last = next(iter(st.read().get("history") or []), {})
            if e.kind != "in-use" or last.get("result") != "paused" or last.get("version") != ver:
                raise
            st.state("paused", paused_reason=last.get("error"), available_version=ver)
            raise Paused(f"{last.get('error')}. It was not tried again now: {e}") from e
        ver = manifest["version"]
        self.log(f"unpacked {ver} -> {release}")

        # Local mods (allow_neo_mods): replay BEFORE anything touches the
        # running box. A conflict pauses this instance's update — never forced.
        replayed = False
        if not first_install and org_setting(L, "allow_neo_mods", False):
            st.state("localmods")
            res = self.ops.localmods_replay(release)
            st.write(localmods=res)
            if not res.get("ok"):
                conflicts = [m.get("name") for m in res.get("mods", []) if m.get("state") == "conflict"]
                reason = (f"local mods conflict with {ver}: {', '.join(map(str, conflicts))}"
                          if conflicts else f"local mod replay failed: {res.get('error') or 'unknown'}")
                st.state("paused", paused_reason=reason, available_version=ver)
                st.record(ver, "paused", error=reason, ok=False)
                if conflicts:
                    self._hold_release(release, manifest, venvs=venvs)
                raise Paused(reason)
            if res.get("tree"):
                release, manifest = self._compose(release, str(res.get("head") or ""))
                self.log(f"local mods applied: {[m.get('name') for m in res.get('mods', [])]}"
                         f" -> {release.name}")
                ver = manifest["version"]
            replayed = True

        out = self._switch(release, manifest, prev, prev_ver, venvs=venvs)
        if out.get("ok") and replayed:
            acc = getattr(self.ops, "localmods_accept", lambda *_: {"ok": True})(
                L.base_release(release), L.base_release(release).name)
            if not acc.get("ok"):  # replaying the old branch next time gives the same answer
                self.log(f"localmods accept: {acc.get('error')}")
        return out

    def _hold_release(self, release: Path, manifest: dict, *, venvs: bool) -> None:
        """Keep a verified release that local changes conflict with, so an
        approved combined version can be built on it. Its Python packages are
        prepared now: the combined version is tested with them."""
        L = self.layout
        if venvs:
            try:
                ensure_venvs(release, manifest, L, voice=self.voice)
            except Exception as e:  # noqa: BLE001 — installing it tries again
                self.log(f"packages for {release.name} are not ready: {type(e).__name__}: {e}")
        tmp = L.held_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": release.name, "at": now_iso()}))
        os.replace(tmp, L.held_file)

    def _local_base(self, req: dict, prev: Path) -> Path:
        """The signed release a local change goes on: the running one, or the
        newer one this updater verified and paused, when REQ names it."""
        L, ver = self.layout, req.get("release")
        if not ver:
            return L.base_release(prev)
        held = L.held_release()
        if held is None or held.name != ver:
            raise UpdateError("this change was combined with a release that is no longer waiting here; "
                              "check for updates and approve the new version")
        cur = L.base_release(prev).name
        if version_key(held.name) <= version_key(cur):
            raise UpdateError(f"refusing downgrade: {held.name} is not newer than {cur}")
        return held

    def _compose(self, base: Path, head: str) -> tuple[Path, dict]:
        """BASE + the local changes at commit HEAD -> a new release dir."""
        if not SHA_RE.match(head):
            raise UpdateError("the local change has no commit id")
        ver = (read_manifest(base) or {}).get("version") or base.name
        tmp = Path(tempfile.mkdtemp(prefix=".delta-", dir=self.layout.releases))
        try:
            self.ops.localmods_export(base, ver, head, tmp / "delta.tar")
            return compose_local(self.layout, base, head, tmp / "delta.tar")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _switch(self, release: Path, manifest: dict, prev: Optional[Path],
                prev_ver: Optional[str], *, venvs: bool) -> dict:
        """Make RELEASE the running one: prepare it, stop, snapshot, migrate,
        flip, start, check. Any failure after the stop puts PREV back."""
        L, st = self.layout, self.status
        ver = manifest["version"]
        # Root runs scripts from the signed release, so it is prepared too.
        trees = [release] + [b for b in (L.base_release(release),) if b != release]
        for t in trees:
            link_data_dirs(t, L, self.service_user if os.geteuid() == 0 else None)
            write_layout(t, L, self.service_user)
        if venvs:
            st.state("venvs")
            self.log("venvs (shared by requirements hash)")
            for t in trees[1:]:
                ensure_venvs(t, manifest, L, voice=self.voice)
            v = ensure_venvs(release, manifest, L, voice=self.voice)
            if "browsers" in v:
                self.log(f"browsers: {v['browsers']}")

        # -- drain, stop, snapshot: the point of no return starts after this --
        L.snapshots.mkdir(mode=0o700, parents=True, exist_ok=True)
        for folder, need in db_room(L):
            _need_space(folder, need)
        if prev is not None:
            st.state("draining")
            deadline = time.monotonic() + DRAIN_SECS
            n = self.ops.inflight_turns()
            while n and time.monotonic() < deadline:
                self.log(f"waiting for {n} in-flight turn(s)")
                time.sleep(5)
                n = self.ops.inflight_turns()
            if n:
                self.log(f"{n} turn(s) still in flight after {DRAIN_SECS}s — the session "
                         "worker drains on stop and resumes the rest after restart")
            st.state("stopping")
            self.waits = False  # this switch's own note from here on
            self._journal("stopped", prev=str(prev), prev_ver=prev_ver, target=str(release),
                          ver=ver, snap=None, migrates=False)
        try:
            if prev is not None:
                self.ops.stop_units()
            st.step("snapshot")
            skipped: list[str] = []
            snap = snapshot_dbs(L, f"pre-{ver}", skipped)
            if prev is not None:
                self._journal("snapshotted", snap=str(snap))
        except Exception as e:  # noqa: BLE001 — neither the code nor the data changed yet
            if prev is not None:
                self._start_again(prev_ver, ver, str(e) if isinstance(e, UpdateError)
                                  else f"{type(e).__name__}: {e}")
            raise
        self.log(f"snapshot {snap.name}: {len(os.listdir(snap)) - 1} db(s)")
        st.write(last_snapshot=str(snap))

        try:
            st.state("migrating")
            if prev is not None and manifest.get("migrations"):  # from here on an undo needs the backup
                self._journal("snapshotted", migrates=True)
            ran = self.ops.run_migrations(release, manifest)
            if ran:
                self.log(f"migrations: {ran}")
            st.state("flipping")
            flip(L, release)
            self.log(f"current -> {release.name}")
            self._activate(release)
            if prev is not None:
                self._journal("activated")
            st.state("restarting")
            self.ops.start_units()
            st.state("health")
            ok, detail = self.ops.health()
            if not ok:
                raise UpdateError(detail)
        except Exception as e:  # noqa: BLE001 — ANY failure rolls back
            err = f"{type(e).__name__}: {e}" if not isinstance(e, UpdateError) else str(e)
            self.log(f"FAILED: {err}")
            if prev is None:
                st.state("failed", error=err)
                st.record(ver, "failed", error=err)
                raise UpdateError(f"first install failed: {err}")
            return self._rollback(prev, prev_ver, snap, ver, err)

        self._switched(release, prev, prev_ver, ver)
        return {"ok": True, "version": ver, "previous": prev_ver, "health": detail,
                **({"not_backed_up": skipped} if skipped else {})}

    def _start_again(self, prev_ver: Optional[str], ver: str, err: str) -> None:
        """The update failed after Neo was stopped and before anything changed."""
        self.log(f"FAILED before anything changed: {err}; starting {prev_ver} again")
        try:
            self.ops.start_units()
            ok, detail = self.ops.health()
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"{type(e).__name__}: {e}"
        if ok:
            self._journal_end({"ok": False, "version": ver, "error": err, "running": prev_ver})
        else:  # the note stays as it is: the next run finds it and starts Neo
            self.waits = True
            err = f"{prev_ver} did not start again: {detail}; {err}"
        self.status.state("idle" if ok else "failed", error=err)
        self.status.record(ver, "failed", error=err)
        raise UpdateError(err, kind=None if ok else "unhealthy")

    def secure_app_units(self) -> None:
        """Best effort, never silent: Settings > Updates shows what is left to do."""
        try:
            left = self.ops.secure_app_units() or ""
        except Exception as e:  # noqa: BLE001 — must not stop or undo an update
            left = f"{type(e).__name__}: {e}"
        if left or self.status.read().get("app_units_problem"):
            self.status.write(app_units_problem=left or None)

    def _switched(self, release: Path, prev: Optional[Path], prev_ver: Optional[str],
                  ver: str) -> None:
        """RELEASE came up healthy: keep it."""
        L, st = self.layout, self.status
        try:
            install_self(L, L.base_release(release))
            if prev is None or L.base_release(prev) != L.base_release(release):
                with contextlib.suppress(FileNotFoundError):
                    L.held_file.unlink()
            removed = prune(L, protect=(release, prev) if prev else (release,))
            if removed:
                self.log(f"pruned {removed}")
        except OSError as e:  # the next update does it; a journal left here could undo this one
            self.log(f"tidying up after the update: {type(e).__name__}: {e}")
        if prev is None or L.base_release(prev) != L.base_release(release):
            st.write(available_version=None)
        st.state("idle", error=None, paused_reason=None, previous_version=prev_ver)
        st.record(ver, "success")
        self._journal_end({"ok": True, "version": ver, "previous": prev_ver})
        self.secure_app_units()
        self.log(f"UPDATE OK: {prev_ver or '(none)'} -> {ver}")

    def _journal_end(self, result: dict) -> None:
        """The switch (or its undo) is over. A local change keeps the journal
        until its approval is settled, so a kill in between still settles it."""
        local = None
        with contextlib.suppress(OSError, ValueError, AttributeError):
            local = json.loads(self.layout.journal_file.read_text()).get("local")
        try:
            if local:
                self._journal("done", result={"action": "apply-local", **result})
                return
        except OSError:  # a full disk: a note left here would undo what people do from now on
            pass
        self._journal_clear()

    def _activate(self, release: Path) -> None:
        """What `current` pointing at a release means outside the tree: its
        unit files and its web UI."""
        base = self.layout.base_release(release)
        flip(self.layout, base, self.layout.vendor)
        render = getattr(self.ops, "render_units", None)
        if render is not None:
            changed = render(base)
            if changed:
                self.log(f"units re-rendered: {changed}")
        if publish_spa(release, self.layout):
            self.log(f"SPA published to {self.layout.web_root}")

    def _rollback(self, prev: Path, prev_ver: Optional[str], snap: Path, ver: str, err: str) -> dict:
        L, st = self.layout, self.status
        st.state("rolling_back", error=err)
        with contextlib.suppress(OSError):  # a full disk: the note there leads to the same undo
            self._journal("rolling_back", prev=str(prev), prev_ver=prev_ver, ver=ver, snap=str(snap))
        self.log(f"ROLLBACK to {prev_ver}")
        steps = []
        data_left: Any = False
        damaged = False
        restored: list[str] = []
        pages = ""
        try:
            with contextlib.suppress(Exception):
                self.ops.stop_units()
            flip(L, prev)
            steps.append("flip")
            try:
                restore_snapshot(L, snap, restored)
                steps.append(f"restore({len(restored)})")
            except Exception as e:  # noqa: BLE001
                # Without a migration the data still fits the release before.
                damaged = getattr(e, "kind", None) == "damaged-backup"
                if self._migrates():
                    raise
                data_left = "partly" if restored else True
                self.log(f"{e}; this update has no migrations, so {prev_ver} starts on the data as it is")
            steps.append("data")
            with contextlib.suppress(OSError):  # a full disk must not keep Neo stopped
                self._journal("restored")
            pages = self._activate_undone(prev, prev_ver)
            self.ops.start_units()
            steps.append("start")
            ok, detail = self.ops.health()
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"{type(e).__name__}: {e}"
        msg = err
        if not ok:
            hint = ""
            # Not undone, and trying again can still work: the note stays for the next run.
            if "data" not in steps and not damaged:
                self.waits, self.undo_waits = True, self._undo_hint(snap, detail)
                with contextlib.suppress(OSError):
                    self._journal("rolling_back", undo_waits=True)
                hint = f"{self.undo_waits}; "
            elif "data" not in steps:
                how = "put back only in part" if restored else "NOT put back"
                hint = (f"Neo is stopped and its data was {how}: {ver} may have changed it, so do "
                        f"not start {prev_ver} before the backup {snap} is back in place; ")
            elif "start" not in steps:
                hint = f"Neo is stopped, start it with: systemctl start {' '.join(UNITS)}; "
            msg = f"{hint}{err}; ROLLBACK ALSO UNHEALTHY: {detail}"
        # Undone but unhealthy: a person is needed. Retrying would restore the
        # old snapshot over whatever they have repaired since.
        res = {"ok": False, "version": ver, "rolled_back": True, "error": msg,
               "running": prev_ver, "data_left": data_left, "unhealthy": not ok, "pages": pages}
        if not self.waits:
            self._journal_end(res)
        if ok:
            self.log(f"rollback healthy on {prev_ver} ({', '.join(steps)})")
            base = L.base_release(L.releases / ver).name
            if base != L.base_release(prev).name:  # a failed local change is not an available update
                st.write(available_version=base)
            st.state("idle", error=err)
            st.record(ver, "rolled_back", rolled_back=True, error=err)
            return {**res, "health": detail}
        self.log(msg)
        st.state("failed", error=msg)
        st.record(ver, "failed", rolled_back=True, error=msg)
        raise UpdateError(msg, kind="unhealthy")

    def _activate_undone(self, prev: Path, prev_ver: Optional[str]) -> str:
        """What is left to say about it: "" when all of it worked."""
        try:
            self._activate(prev)
            return ""
        except Exception as e:  # noqa: BLE001 — the health check says whether Neo works
            self.log(f"unit files or web app of {prev_ver}: {type(e).__name__}: {e}")
            return (f" The web pages may still be those of the failed version ({one_line(str(e), 120)}); "
                    "the next update replaces them.")

    def _migrates(self) -> bool:
        """Whether the update in the journal has migrations; not known counts as yes."""
        with contextlib.suppress(OSError, ValueError, AttributeError):
            return json.loads(self.layout.journal_file.read_text()).get("migrates") is not False
        return True

    # -- local changes -----------------------------------------------------

    def apply_local(self, req: dict) -> dict:
        """Run an approved local change: REQ names the commit (``sha``) in
        <data>/src.git and the approval it rides on. Same switch as an update,
        so a change that breaks Neo is undone the same way."""
        out = {"action": "apply-local", "sha": str(req.get("sha") or "")[:40],
               "branch": str(req.get("branch") or "")[:200],
               "approval_id": req.get("approval_id"), "started_at": now_iso()}
        deadline = time.monotonic() + LOCAL_LOCK_WAIT_SECS
        while True:
            try:
                self.recover_interrupted()
                with self.lock():
                    out.update(self._apply_local(req, out))
                    if self.layout.journal_file.exists() and not self.waits:
                        with contextlib.suppress(OSError):
                            self._journal("done", result=out)
                break
            except Busy as e:  # an update is installing; this change waits for it
                if time.monotonic() >= deadline:
                    out.update(ok=False, error=str(e))
                    break
                time.sleep(5)
            except UpdateError as e:
                if e.kind != "half-restored":
                    raise
                out.update(ok=False, error=str(e))
                break
        out["finished_at"] = now_iso()
        out["message"] = user_message(out, current=self.layout.current_version(),
                                      shown=self.layout.shown)
        self.status.write(last_message=out["message"])
        self._settle_local(out)
        return out

    def _apply_local(self, req: dict, out: dict) -> dict:
        L, st = self.layout, self.status
        try:
            self._refuse_half_restored()
            self._refuse_undo_waits()
            if self.waits:  # its note would be lost, and with it the next try to start Neo
                raise UpdateError("Neo did not start again after an earlier update", kind="unhealthy")
            self._journal_new()
            prev, prev_ver = L.current_release(), L.current_version()
            if prev is None:
                raise UpdateError("no current release")
            self._check_local_request(req)
            self._journal("requested", prev=str(prev), prev_ver=prev_ver, ver="the local change",
                          local={k: out[k] for k in ("sha", "branch", "approval_id", "started_at")})
            st.begin_install(from_version=prev_ver, with_mods=True, by=str(req.get("by") or "")[:200])
            st.state("localmods", error=None)
            base = self._local_base(req, prev)
            self._check_approved_commits(req, base)
            release, manifest = self._compose(base, str(req["sha"]))
            self.log(f"local change {req['sha'][:12]} -> {release.name}")
            res = self._switch(release, manifest, prev, prev_ver, venvs=True)
            if res.get("ok") and base != L.base_release(prev):
                st.write(localmods={"ok": True, "version": base.name, "mods": []})
        except Exception as e:  # noqa: BLE001 — nothing was switched, or the rollback said so
            err = str(e) if isinstance(e, UpdateError) else f"{type(e).__name__}: {e}"
            self.log(f"local change refused: {err}")
            if getattr(e, "kind", None) != "unhealthy" and st.read().get("state") != "failed":
                st.write(state="idle", error=err)
            st.end_install("failed", error=err)
            return {"ok": False, "error": err, "unhealthy": getattr(e, "kind", None) == "unhealthy"}
        st.end_install("success" if res.get("ok") else "rolled_back",
                       to_version=res.get("version"), error=res.get("error"),
                       rolled_back_to=res.get("running"))
        return res

    def _check_local_request(self, req: dict) -> None:
        """The setting is on and the named approval is open."""
        L = self.layout
        if org_setting(L, "allow_neo_mods", False) is not True:
            raise UpdateError("changing Neo's own code is off (Settings > Updates, Let Neo change itself)")
        if not SHA_RE.match(str(req.get("sha") or "")):
            raise UpdateError("the request names no commit")
        aid = req.get("approval_id")
        row = None
        if isinstance(aid, int) and not isinstance(aid, bool):
            try:
                row = _db_row(L, "SELECT branch, status FROM selfmod_promotions WHERE id = ?",
                              aid, wait=30)
            except sqlite3.Error as e:
                raise UpdateError(f"cannot read the approval: {e}")
        if not row or row[0] != req.get("branch") or row[1] != "approved":
            raise UpdateError("no open approval for this change")

    def _check_approved_commits(self, req: dict, base: Path) -> None:
        """What is installed is what was approved: every commit the request is
        made of has an open approval of its own, the named one among them."""
        ver = (read_manifest(base) or {}).get("version") or base.name
        made, named = self.ops.localmods_made_of(base, ver, str(req["sha"])), False
        try:
            for c in made:
                row = _db_row(self.layout, "SELECT MAX(id = ?), COUNT(*) FROM selfmod_promotions "
                                           "WHERE sha = ? AND status = 'approved'",
                              req["approval_id"], c, wait=30)
                if not row or not row[1]:
                    raise UpdateError(f"commit {c[:12]} in this change was never approved")
                named = named or bool(row[0])
        except sqlite3.Error as e:
            raise UpdateError(f"cannot read the approval: {e}")
        if not named:
            raise UpdateError("the approved commit is not in this change")

    # -- feed --------------------------------------------------------------

    def check_feed(self, channel: Optional[str] = None) -> Optional[dict]:
        L, st = self.layout, self.status
        env = read_env_file(L.env_file)
        feed = os.environ.get("NEO_FEED_URL") or env.get("NEO_FEED_URL")
        self.no_feed = not feed
        channel = channel or org_setting(L, "update_channel", "stable")
        if not feed:
            st.write(last_check_at=now_iso(), channel=channel,
                     last_check_error="no NEO_FEED_URL configured")
            return None
        pointer, raw, psig = self._fetch_pointer(feed, channel)
        if not psig:
            # The publisher always signs pointers (tools/neo_release.py); an
            # unsigned one is a mirror or MITM choosing what this box installs.
            st.write(last_check_at=now_iso(), channel=channel,
                     last_check_error="feed pointer is UNSIGNED")
            raise UpdateError("feed pointer is UNSIGNED; refusing it", kind="unsigned-pointer")
        verify_digest_sig(hashlib.sha256(raw).digest(), psig.encode(), L.pubkey)
        cur = L.current_version()
        avail = pointer.get("version")
        man = pointer.get("manifest")
        if isinstance(avail, str) and isinstance(man, dict):
            L.feed_names[avail] = man.get("release_name")
        newer = bool(avail) and (cur is None or version_key(avail) > version_key(cur))
        # The signature says who wrote it, not that it answers this question: a feed
        # or mirror could hand over another channel's pointer, or an old one.
        said, until = pointer.get("channel"), pointer.get("expires_at")
        bad = (f"the feed answered for channel {said!r}, not {channel!r}"
               if said is not None and said != channel else
               "the feed pointer has expired"
               if newer and isinstance(until, (int, float)) and time.time() > until else None)
        if bad:
            st.write(last_check_at=now_iso(), channel=channel, last_check_error=bad,
                     available_version=None)
            raise UpdateError(f"{bad}; refusing it", kind="wrong-pointer")
        st.write(last_check_at=now_iso(), channel=channel, last_check_error=None,
                 available_version=avail if newer else None)
        pointer["_feed"] = feed
        pointer["_newer"] = newer
        return pointer

    def _feed_client(self):
        """C's instance client when this box has redeemed an invite, else None.

        Enrolled = signed requests only: the publisher's feed refuses unsigned
        ones, so an enrolled box must never quietly fall back to a plain fetch
        (that fallback is what hid a constructor TypeError at integration)."""
        code = str(self.layout.vendor_release() or self.layout.current)  # root: signed code only
        sys.path.insert(0, code)
        try:
            from neo.core import neo_feed_client as fc  # type: ignore
        except Exception:  # noqa: BLE001 — release without the client
            return None
        finally:
            with contextlib.suppress(ValueError):
                sys.path.remove(code)
        if os.geteuid() == 0:   # its own way opens Neo's database as root
            fc.share_usage_stats_enabled = lambda: org_setting(self.layout, "share_usage_stats", False) is True

        def ask(req, timeout):  # its address is in that folder too: a web page of a sane size, or nothing
            if urllib.parse.urlsplit(req.full_url).scheme not in ("http", "https"):
                raise fc.FeedClientError("the address of the update feed is not a web address")
            try:
                return _bounded(urllib.request.urlopen(req, timeout=timeout))
            except urllib.error.HTTPError as e:
                raise _bounded(e)
        client = fc.FeedClient(self.layout.data, urlopen=ask)

        def meta() -> dict:     # that folder is Neo's: a named pipe there would hold root for ever
            try:
                got = json.loads(read_plain(client.meta_path))
            except (OSError, ValueError, RecursionError):
                return {}
            return got if isinstance(got, dict) else {}
        client.meta = meta
        from neo.core import neo_feed_proto as proto  # type: ignore

        def key(create=False):  # nor through a link, or without end
            try:
                return proto.load_private(read_plain(client.key_path, 4096, raw=True))
            except (OSError, ValueError) as e:
                raise fc.FeedClientError(f"no instance key that can be read: {e}") from None
        client._key = key
        return client if client.status().get("enrolled") else None

    def _fetch_pointer(self, feed: str, channel: str) -> tuple[dict, bytes, Optional[str]]:
        client = self._feed_client()
        if client is not None:
            res = client.check(channel=channel)
            pointer = dict(res["pointer"])
            pointer["_via_client"] = True
            return pointer, res["raw"], res.get("pointer_sig")
        # No invite: the feed's open paths, or a plain mirror. Same signatures.
        base, is_open = f"{feed.rstrip('/')}/v1", True
        url = f"{base}/open/channels/{channel}.json"
        try:
            raw = _fetch(url)
        except urllib.error.URLError as e:
            if isinstance(e, urllib.error.HTTPError) or feed.startswith("file:"):
                url, is_open = f"{base}/channels/{channel}.json", False
                raw = _fetch(url)
            else:
                raise
        psig = None
        with contextlib.suppress(Exception):
            psig = _fetch(url + ".sig").decode().strip()
        pointer = json.loads(raw)
        if is_open and isinstance(pointer, dict) and pointer.get("url"):
            pointer["url"] = f"{base}/open/artifacts/" + Path(urllib.parse.urlparse(str(pointer["url"])).path).name
        return pointer, raw, psig

    def download(self, pointer: dict) -> tuple[Path, Path]:
        L = self.layout
        feed = pointer["_feed"]
        url = urllib.parse.urljoin(feed.rstrip("/") + "/", pointer["url"])
        L.downloads.mkdir(mode=0o700, parents=True, exist_ok=True)
        name = Path(urllib.parse.urlparse(url).path).name
        dest = L.downloads / name
        sig = L.downloads / (name + ".sig")
        for old in L.downloads.glob("*.part"):  # left by a killed run
            old.unlink(missing_ok=True)
        client = self._feed_client() if pointer.get("_via_client") else None
        try:
            with _plain_disk_full():
                if client is not None:  # signed GETs (artifact + its .sig when published)
                    client.download(pointer["url"], dest)
                    # This file and the client can be from different releases.
                    got = getattr(client, "last_sha256", None) or sha256_file(dest)
                else:
                    got = _download(url, dest)
            want = pointer.get("sha256")
            if want and want.lower() != got:
                raise UpdateError(_mismatch(want, got))
            if pointer.get("sig"):
                sig.write_bytes(pointer["sig"].encode())
            elif client is None:
                sig.write_bytes(_fetch(url + ".sig"))
            if not sig.is_file():
                raise UpdateError(f"no signature for {name}")
        except BaseException:
            dest.unlink(missing_ok=True)
            raise
        return dest, sig

    def report_result(self, res: Optional[dict]) -> bool:
        """Tell the publisher how an update went, ONLY when the org setting
        share_usage_stats is on (default off). Gated twice: here, from the
        instance DB, and again inside FeedClient.report. Never raises: a
        report must not change an update's outcome. Returns whether one was sent."""
        L = self.layout
        if org_setting(L, "share_usage_stats", False) is not True:
            return False
        if not res or res.get("action") in ("checked", "outside-window", "up-to-date", "no-feed"):
            return False  # nothing was installed; nothing to report
        if res.get("paused"):
            result, health = "paused_conflict", "ok"
        elif res.get("ok"):
            result, health = "success", "ok"
        elif res.get("rolled_back"):
            result, health = "rolled_back", "degraded"
        else:
            result, health = "failed", "failing"
        try:
            os.environ.setdefault("NEO_DATA", str(L.data))
            client = self._feed_client()
            if client is None:
                return False
            return bool(client.report(L.current_version() or "", health, result))
        except Exception as e:  # noqa: BLE001
            self.log(f"report skipped: {type(e).__name__}: {e}")
            return False

    def run_feed_update(self, *, honour_settings: bool) -> dict:
        L, st = self.layout, self.status
        self._refuse_undo_waits()
        self._refuse_half_restored()
        if honour_settings:
            mode = org_setting(L, "update_mode", "manual")
            if mode != "auto":
                p = self.check_feed()
                return {"ok": True, "action": "checked", "mode": mode,
                        "available": (p or {}).get("version") if (p or {}).get("_newer") else None}
            window = org_setting(L, "update_window", "02:00-05:00")
            if not in_window(str(window)):
                return {"ok": True, "action": "outside-window", "window": window}
        t0 = now_iso()
        # A person who pressed the button sees how it ended, also when nothing was installed.
        # Another updater's open record is not ours to end.
        pressed = not honour_settings and not st.install_active()
        if pressed:
            st.begin_install(from_version=L.current_version(), started_at=t0,
                             with_mods=bool(org_setting(L, "allow_neo_mods", False)))
        st.state("checking")
        try:
            p = self.check_feed()
        except Exception as e:  # noqa: BLE001 — record, then re-raise unchanged
            err = str(e) if isinstance(e, UpdateError) else f"the check failed: {type(e).__name__}: {e}"
            if pressed:
                st.end_install("failed", error=err)
            if not st.install_active():
                st.state("idle", error=err)  # or the page says "checking" until the next check
            raise
        if not p and not honour_settings and self.no_feed:
            # An explicit "update now" with no feed must not say "up-to-date".
            if pressed:
                st.end_install("failed", error="no update feed is set up")
            st.state("idle")
            return {"ok": False, "action": "no-feed", "current": L.current_version(),
                    "error": "no update feed is configured (NEO_FEED_URL), so there is nothing to "
                             "check. Install a signed package directly: neo_update.py --artifact "
                             "<package> --sig <package>.sig"}
        if not p or not p.get("_newer"):
            if pressed:
                st.end_install("up-to-date")
            st.state("idle")
            return {"ok": True, "action": "up-to-date", "current": L.current_version()}
        st.begin_install(from_version=L.current_version(), to_version=p.get("version"),
                         with_mods=bool(org_setting(L, "allow_neo_mods", False)), started_at=t0)
        st.state("downloading", available_version=p.get("version"))
        try:
            with self.lock():  # two runs would write the same partial file
                tar, sig = self.download(p)
        except Busy:  # the other run's record is not ours to end
            raise
        except Exception as e:  # noqa: BLE001 — record, then re-raise unchanged
            err = str(e) if isinstance(e, UpdateError) else f"download failed: {type(e).__name__}: {e}"
            st.end_install("failed", error=err)
            st.state("idle", error=err)  # or the page says "downloading" until the next check
            raise
        return self.install_artifact(tar, sig, expect_sha256=p.get("sha256"))


def _bounded(r, cap: int = 16 << 20, limit_s: float = 120):
    """R whose read() of everything ends: at CAP bytes, and after LIMIT_S. A package is
    read in pieces, which this leaves alone."""
    whole = r.read

    def read(n: Optional[int] = None) -> bytes:
        if n is not None and n >= 0:
            return whole(n)
        got, end = b"", time.monotonic() + limit_s
        while piece := getattr(r, "read1", whole)(65536):
            got += piece
            if len(got) > cap or time.monotonic() > end:
                raise OSError("the update feed's answer is too long")
        if getattr(r, "length", None):      # what is still missing; read1 does not say so
            raise OSError("the update feed's answer stopped early")
        return got
    r.read = read
    return r


def _fetch(url: str, timeout: int = 120) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read()


def _download(url: str, dest: Path, timeout: int = 120) -> str:
    """URL -> DEST through DEST.part; returns the sha256. A body shorter than
    the server announced is an error: read(n) does not raise for it.
    FeedClient.download does the same for a signed feed."""
    part = dest.with_name(dest.name + ".part")
    part.unlink(missing_ok=True)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r, open(part, "xb") as f:
            size = str(r.headers.get("Content-Length") or "")
            _need_space(part.parent, int(size) if size.isdigit() else 0)
            n, digest = _copy(r, f, part.parent)
        if size.isdigit() and n != int(size):
            raise UpdateError(f"the download stopped early: {n} of {size} bytes")
        os.replace(part, dest)
        return digest
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def request_install(layout: Layout, by: str = "") -> dict:
    """Non-root (the web app's button): drop a request file. The
    neo-updater.path unit starts the root updater on it — no sudo."""
    layout.data.mkdir(parents=True, exist_ok=True)
    req = {"action": "install-now", "at": now_iso(), "by": by}
    tmp = layout.request_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(req))
    os.replace(tmp, layout.request_file)
    Status(layout).write(state="requested")
    return {"ok": True, "requested": True}


OS_SECURITY_TIMEOUT = _env_number("NEO_OS_SECURITY_TIMEOUT", 1800)


def apply_os_security(layout: Layout, by: str = "",
                      run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> dict:
    """Install pending Ubuntu SECURITY updates now (Settings > Updates >
    "Apply security updates now"), instead of waiting for the daily timer.

    Root only (neo-updater.service). Same signed path the timer uses:
    refresh the package lists, then ``unattended-upgrade``, which installs
    only from the origins its config allows (the -security pocket by
    default) and verifies every package against Ubuntu's archive key. Never
    reboots; a fix that needs one shows up as reboot_required. The result
    lands in update-status.json under ``os_security``."""
    st = Status(layout)
    started = now_iso()
    st.write(os_security={"state": "running", "started_at": started, "by": by})
    env = dict(os.environ, DEBIAN_FRONTEND="noninteractive", LC_ALL="C")
    steps = (["apt-get", "update", "-qq"], ["unattended-upgrade", "-v"])
    res: dict = {"ok": True, "action": "os-security", "started_at": started, "by": by}
    for cmd in steps:
        try:
            r = run(cmd, capture_output=True, text=True, timeout=OS_SECURITY_TIMEOUT, env=env)
        except (OSError, subprocess.SubprocessError) as e:
            res.update(ok=False, error=f"{cmd[0]}: {type(e).__name__}: {e}")
            break
        if r.returncode != 0:
            tail = ((r.stderr or "") + (r.stdout or "")).strip().splitlines()[-3:]
            res.update(ok=False, error=f"{' '.join(cmd)} exited {r.returncode}: {' | '.join(tail)}"[:400])
            break
        if cmd[0] == "unattended-upgrade":
            found = re.findall(r"Packages that will be upgraded: (.*)", r.stdout or "")
            res["installed"] = sorted(set(found[-1].split())) if found else []
    res["finished_at"] = now_iso()
    if "installed" in res:
        res["package_count"] = len(res["installed"])
    t0, t1 = _epoch(started), _epoch(res["finished_at"])
    if t0 is not None and t1 is not None:
        res["duration_s"] = max(0, int(round(t1 - t0)))
    if not res["ok"]:
        res["reason"] = one_line(res.get("error"))
    st.write(os_security={"state": "done" if res["ok"] else "failed", **res})
    return res


def request_os_security(layout: Layout, by: str = "") -> dict:
    """Non-root (the web app's button): queue an OS security run."""
    layout.data.mkdir(parents=True, exist_ok=True)
    tmp = layout.request_file.with_suffix(".tmp")
    tmp.write_text(json.dumps({"action": "os-security", "at": now_iso(), "by": by}))
    os.replace(tmp, layout.request_file)
    Status(layout).write(os_security={"state": "requested", "by": by, "requested_at": now_iso()})
    return {"ok": True, "requested": True}


# -- the OS lane: the two root actions a git-checkout server may ask for ------
#
# A packaged instance hands every root job to neo-updater through
# update-request.json. A server built by hand from a git checkout has no
# neo-updater, so Settings > Updates could only print a command. The OS lane
# (tools/os_lane_install.sh, units neo-os-lane.path/.service) runs a ROOT-OWNED
# COPY of this file with --os-lane, which honours exactly two actions and
# nothing else: install pending Ubuntu security updates, and restart the
# server. It never installs Neo code: on a checkout that is the promotion
# engine's job, and a lane that ran repo code as root would hand root to
# anyone who can edit the repo.

LANE_ACTIONS = ("os-security", "reboot", "maintenance")
REBOOT_REQUIRED_FILE = Path("/var/run/reboot-required")
# A restart refuses inside this window after boot, so nothing that can write
# the request file can hold the server in a reboot loop.
REBOOT_MIN_UPTIME_SECS = _env_number("NEO_REBOOT_MIN_UPTIME_SECS", 1800)
REQUEST_MAX_BYTES = 4096


def lane_request_file(layout: Layout) -> Path:
    return Path(os.environ.get("NEO_OS_LANE_REQUEST")
                or layout.data / "os-lane" / "request.json")


def read_request(path: Path) -> dict:
    """Read a request a NON-ROOT writer left for root: never follow a symlink
    (it could point root at any file), cap the size, and treat anything that
    is not a JSON object as no request."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return {}
    try:
        import stat as _stat  # noqa: WPS433
        if not _stat.S_ISREG(os.fstat(fd).st_mode):
            return {}
        raw = os.read(fd, REQUEST_MAX_BYTES + 1)
    except OSError:
        return {}
    finally:
        os.close(fd)
    if len(raw) > REQUEST_MAX_BYTES:
        return {}
    try:
        req = json.loads(raw.decode("utf-8", "replace"))
    except (ValueError, RecursionError):
        return {}
    return req if isinstance(req, dict) and not too_deep(req) else {}


def _uptime_secs() -> Optional[float]:
    try:
        return float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def apply_reboot(layout: Layout, by: str = "",
                 run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                 uptime: Callable[[], Optional[float]] = _uptime_secs) -> dict:
    """Restart the server (Settings > Updates > "Restart server"), which is
    what loads an installed kernel / libc fix. Root only.

    ``systemctl reboot`` is the graceful path: every unit gets its normal stop,
    so the session worker drains streaming turns and resumes them at boot.
    Refuses within REBOOT_MIN_UPTIME_SECS of the last boot."""
    st = Status(layout)
    up = uptime()
    if up is not None and up < REBOOT_MIN_UPTIME_SECS:
        res = {"ok": False, "action": "reboot", "by": by, "at": now_iso(),
               "error": f"refused: the server restarted {int(up // 60)} min ago "
                        f"(minimum {REBOOT_MIN_UPTIME_SECS // 60} min between restarts)"}
        st.write(reboot={"state": "refused", **res})
        return res
    st.write(reboot={"state": "rebooting", "by": by, "at": now_iso()})
    try:
        r = run(["systemctl", "reboot"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        res = {"ok": False, "action": "reboot", "by": by, "at": now_iso(),
               "error": f"systemctl reboot: {type(e).__name__}: {e}"}
        st.write(reboot={"state": "failed", **res})
        return res
    if r.returncode != 0:
        res = {"ok": False, "action": "reboot", "by": by, "at": now_iso(),
               "error": f"systemctl reboot exited {r.returncode}: "
                        f"{((r.stderr or '') + (r.stdout or '')).strip()[:300]}"}
        st.write(reboot={"state": "failed", **res})
        return res
    return {"ok": True, "action": "reboot", "by": by}


def apply_maintenance(layout: Layout, by: str = "",
                      run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                      uptime: Callable[[], Optional[float]] = _uptime_secs,
                      reboot_flag: Optional[Path] = None) -> dict:
    """Scheduled maintenance (Settings > Updates > "Restart automatically"):
    install pending security updates, then restart ONLY if the server says it
    needs one (/var/run/reboot-required). Nothing new is allowed here: it is
    the two existing actions in order, and the restart keeps its uptime
    guard. A failed install never restarts."""
    res = apply_os_security(layout, by, run=run)
    out: dict = {"ok": bool(res.get("ok")), "action": "maintenance", "by": by,
                 "os_security": res, "rebooted": False}
    if not res.get("ok"):
        return out
    flag = reboot_flag if reboot_flag is not None else REBOOT_REQUIRED_FILE
    if not flag.exists():
        return out
    rb = apply_reboot(layout, by, run=run, uptime=uptime)
    out.update(ok=bool(rb.get("ok")), reboot=rb, rebooted=bool(rb.get("ok")))
    return out


def run_lane_request(layout: Layout, *, run=subprocess.run, uptime=_uptime_secs) -> dict:
    """neo-os-lane.service: consume one lane request. Unknown actions are
    refused, never mapped onto something else."""
    path = lane_request_file(layout)
    req = read_request(path)
    try:
        path.unlink()
    except OSError:
        pass
    action = str(req.get("action") or "")
    by = str(req.get("by") or "")[:200]
    if action not in LANE_ACTIONS:
        return {"ok": False, "error": f"refused: unknown lane action {action[:40]!r}"}
    if action == "reboot":
        return apply_reboot(layout, by, run=run, uptime=uptime)
    if action == "maintenance":
        return apply_maintenance(layout, by, run=run, uptime=uptime)
    return apply_os_security(layout, by, run=run)


def main(argv: Optional[list[str]] = None) -> int:
    os.umask(0o022)  # a private umask from the shell would lock the service user out of the venvs
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--status", action="store_true")
    g.add_argument("--check", action="store_true")
    g.add_argument("--auto", action="store_true")
    g.add_argument("--install-now", action="store_true")
    g.add_argument("--os-security-now", action="store_true")
    g.add_argument("--artifact")
    g.add_argument("--recover", action="store_true",
                   help="finish or undo an update that was interrupted (also done first by every update)")
    g.add_argument("--from-request", action="store_true",
                   help="neo-updater.path: consume update-request.json")
    g.add_argument("--os-lane", action="store_true",
                   help="neo-os-lane.path: consume os-lane/request.json (os-security | reboot | maintenance only)")
    ap.add_argument("--sig")
    ap.add_argument("--first-install", action="store_true")
    ap.add_argument("--voice", action="store_true",
                    help="build the voice channel's venv (automatic once neo-voice is installed)")
    ap.add_argument("--no-venvs", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--by", default="")
    a = ap.parse_args(argv)
    try:
        L = Layout()
    except UpdateError as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 2
    if a.status:
        print(json.dumps(Status(L).read(), indent=2))
        return 0
    if a.install_now and os.geteuid() != 0:
        print(json.dumps(request_install(L, a.by)))
        return 0
    if a.os_security_now:
        res = (apply_os_security(L, a.by) if os.geteuid() == 0
               else request_os_security(L, a.by))
        print(json.dumps(res))
        return 0 if res.get("ok") else 3
    if a.os_lane:
        if os.geteuid() != 0:
            print(json.dumps({"ok": False, "error": "--os-lane runs as root (neo-os-lane.service)"}))
            return 2
        L.data.mkdir(parents=True, exist_ok=True)
        fd = os.open(L.root / "os-lane.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print(json.dumps({"ok": False, "error": "a lane action is already running"}))
                return 2
            res = run_lane_request(L)
        finally:
            os.close(fd)
        print(json.dumps(res, default=str))
        return 0 if res.get("ok") else 3
    up = Updater(L, voice=True if a.voice else None)
    if os.geteuid() == 0 and L.current.exists():
        up.ensure_vendor()
    try:
        if a.recover:
            res = up.recover_interrupted()
            print(json.dumps(res, default=str))
            return 3 if res.get("needs_person") else 0
        if a.from_request or a.auto or a.install_now or a.artifact:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                up.ops.watch_requests()
            up.secure_app_units()
            for step in (up.ops.stop_private_network_apps, up.ops.check_wide_unit_right):
                with contextlib.suppress(OSError, subprocess.SubprocessError, UpdateError):
                    step()
        if a.from_request or a.auto or a.install_now:
            try:
                rec = up.recover_interrupted()
                if rec.get("action") == "recovered":
                    print(json.dumps(rec, default=str))
            except UpdateError as e:
                # A live updater owns that journal, or a restore was cut off: the step below
                # waits or refuses, once the request is taken (left there it starts this again).
                if not isinstance(e, Busy) and e.kind != "half-restored":
                    raise
        if a.check:
            p = up.check_feed()
            print(json.dumps({"current": L.current_version(),
                              "available": (p or {}).get("version") if (p or {}).get("_newer") else None}))
            return 0
        if a.from_request:
            asked = os.path.exists(L.request_file)  # Path's own raises for some links
            if asked:
                req = read_request(L.request_file)  # no symlink, size-capped
                try:
                    L.request_file.unlink()
                except OSError as e:  # a folder, say: no request, and no reason to skip the scheduled check
                    print(f"the update request cannot be taken: {e}", file=sys.stderr)
                    asked = False
            if not asked:
                res = up.run_feed_update(honour_settings=True)
            else:
                if isinstance(req, dict) and req.get("action") == "os-security":
                    # Not a Neo update: report nothing to the feed.
                    with up.lock():
                        res = apply_os_security(L, str(req.get("by") or ""))
                    print(json.dumps(res, default=str))
                    return 0 if res.get("ok") else 3
                if isinstance(req, dict) and req.get("action") in ("reboot", "maintenance"):
                    with up.lock():
                        res = (apply_reboot(L, str(req.get("by") or ""))
                               if req.get("action") == "reboot"
                               else apply_maintenance(L, str(req.get("by") or "")))
                    print(json.dumps(res, default=str))
                    return 0 if res.get("ok") else 3
                if isinstance(req, dict) and req.get("action") == "apply-local":
                    res = up.apply_local(req)
                    print(json.dumps(res, default=str))
                    return 0 if res.get("ok") else 3
                res = up.run_feed_update(honour_settings=False)
        elif a.auto:
            res = up.run_feed_update(honour_settings=True)
        elif a.install_now:
            res = up.run_feed_update(honour_settings=False)
        else:
            sig = Path(a.sig or (a.artifact + ".sig"))
            res = up.install_artifact(Path(a.artifact), sig, first_install=a.first_install,
                                      venvs=not a.no_venvs)
    except Paused as e:
        if a.from_request or a.auto or a.install_now:
            up.report_result({"ok": False, "paused": True})
        msg = user_message(err=e, current=L.current_version(), shown=L.shown)
        up.status.write(last_message=msg)
        print(json.dumps({"ok": False, "paused": True, "reason": str(e), "message": msg}))
        return 4
    except UpdateError as e:
        msg = user_message(err=e, current=L.current_version(), shown=L.shown)
        up.status.write(state=up.status.read().get("state") if up.status.read().get("state") in
                        ("failed", "paused") else "idle", error=str(e), last_message=msg)
        print(json.dumps({"ok": False, "error": str(e), "message": msg}))
        return 2
    if a.from_request or a.auto or a.install_now:
        up.report_result(res)  # no-op unless share_usage_stats is on
    res.setdefault("message", user_message(res, current=L.current_version(), shown=L.shown))
    if res.get("action") not in ("checked", "outside-window"):  # keep the last real outcome
        up.status.write(last_message=res["message"])
    print(json.dumps(res, default=str))
    return 0 if res.get("ok") else 3


if __name__ == "__main__":
    plain_output()
    sys.exit(main())
