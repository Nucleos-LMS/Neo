"""Publisher job runner: the detached half of /api/neo/releases.

The web route never builds anything itself. It checks the gates, then hands a
job to ``tools/detach.py`` which runs::

    python3 -m neo.release.job cut-beta --sha <sha> --by <email> --job <id>
    python3 -m neo.release.job publish-stable --version <v> --by <email> --job <id>

This module re-checks every gate (a job file can be started by hand), calls
``tools/neo_release.py --key vault:<label>`` and records the outcome as JSON
the route lists. The CLI reads the PEM from the vault straight into memory
(neo/release/keystore.py): the key is never printed, never logged and never on
disk outside the vault, not even as a temp file.

Paths (all overridable, defaults per the shared contract):
    NEO_DATA             the instance state dir (neo.core.paths.data())
    NEO_FEED_DIR         $NEO_DATA/feed          (C serves it)
    NEO_RELEASE_OUT      $NEO_DATA/release-builds
    NEO_PUBLISHER_JOBS   $NEO_DATA/publisher-jobs
    NEO_SIGNING_KEY_LABEL  vault entry label holding the PEM (kind "note")
    NEO_RELEASE_DESKTOP  "off" skips the desktop app (recorded on the job);
                         anything else builds it (the default)
    NEO_RELEASE_ALLOW_UNSIGNED_MAC  exactly "1" lets a rehearsal go on with Mac
                         apps that have no Developer ID signature (off by
                         default; the job's output says so)

THE DESKTOP APP. A cut-beta builds the NEUTRAL desktop
app from the same commit (``tools/publish_desktop.sh --neutral --out DIR``)
and ships it in the release (``neo_release.py --desktop DIR``), so every
instance serves the app from its own origin. The build is cached under
``$NEO_RELEASE_OUT/desktop-cache/<key>``, keyed by the desktop/ tree, the
build scripts and the signing config, so a cut whose desktop code did not
change reuses it. A desktop build that FAILS fails the cut: a release that
silently shipped without the app is the 404 this exists to end. So does an
INCOMPLETE one: publish_desktop.sh only warns when the Windows installer maker,
a tunnel program or Mac signing is missing (right for a server's own copy), so
build_desktop checks the tools before a release build and the files after it.
The tools are also checked at the very start of a cut, before the installed
test, which can take 90 minutes.

THE INSTALLED TEST. Before anything is built or signed
a cut-beta installs a package of that commit on a throwaway box and ships,
breaks and updates it (``installed_test``). No pass, no release.

Who can write where: when $NEO_DATA is not writable by the user running the
job (a box where root made it and promotions run as the service user), the
job uses ~/.neo-release/ instead (NEO_USER_DATA_DIR overrides), and the job
list reads both. NEO_DATA / NEO_RELEASE_OUT /
NEO_PUBLISHER_JOBS still pin a directory outright. The first build on a machine
downloads the desktop build tools (npm ci, from desktop/package-lock.json)
and the Electron zips into THAT user's caches (~/.npm, ~/.cache/electron);
later builds reuse them.
"""
from __future__ import annotations

import argparse
import base64
import glob
import json
import os
import pwd
import re
import hashlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
import zlib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CLI = REPO / "tools" / "neo_release.py"
DEFAULT_KEY_LABEL = "neo-publisher-signing-key"  # == keystore.DEFAULT_KEY_LABEL
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
JOB_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")


class GateError(Exception):
    """A publisher precondition is not met; the caller refuses."""


class DesktopBuildError(Exception):
    """The neutral desktop app could not be built; the cut fails."""


class InstalledTestError(Exception):
    """The installed test did not pass; the cut fails and nothing is published."""


# ---------------------------------------------------------------- paths

def data_dir() -> Path:
    """The instance state dir (NEO_DATA, else the install's .neo-layout)."""
    from neo.core import paths
    return paths.data()


def feed_dir() -> Path:
    v = os.environ.get("NEO_FEED_DIR", "").strip()
    return Path(v) if v else data_dir() / "feed"


def _usable(d: Path, *, files: tuple[str, ...] = ()) -> bool:
    """Can THIS process create and rewrite things in ``d``? A dir that does
    not exist yet is judged by its nearest existing parent."""
    p = d
    while not p.exists():
        if p.parent == p:
            return False
        p = p.parent
    if not os.access(p, os.W_OK | os.X_OK):
        return False
    return all(os.access(d / f, os.W_OK) for f in files if (d / f).exists())


def user_data_dir() -> Path:
    """Where a publisher job keeps its state when the shared data dir belongs
    to another user (root made $NEO_DATA; promotions run as the service
    user). Overridable for tests."""
    v = os.environ.get("NEO_USER_DATA_DIR", "").strip()
    return Path(v) if v else Path.home() / ".neo-release"


def _shared_or_own(name: str, *, files: tuple[str, ...] = ()) -> Path:
    # For a while every promotion failed to queue the desktop
    # sync with "PermissionError: .../publisher-jobs/.launch.lock": the dirs
    # are root's, the promotion runs as echo, so desktop 0.8.6 was merged and
    # never served. An explicit NEO_* override still wins; with
    # none, a dir this process can't write falls back to its own.
    shared = data_dir() / name
    if "NEO_DATA" in os.environ or _usable(shared, files=files):
        return shared
    return user_data_dir() / name


def out_dir() -> Path:
    v = os.environ.get("NEO_RELEASE_OUT", "").strip()
    return Path(v) if v else _shared_or_own("release-builds")


def jobs_dir() -> Path:
    v = os.environ.get("NEO_PUBLISHER_JOBS", "").strip()
    return Path(v) if v else _shared_or_own("publisher-jobs", files=(".launch.lock",))


def key_label() -> str:
    return os.environ.get("NEO_SIGNING_KEY_LABEL", "").strip() or DEFAULT_KEY_LABEL


# ---------------------------------------------------------------- gates

def publisher_enabled() -> bool:
    try:
        from neo.core import org_config
        return bool(org_config.get("publisher_enabled", False))
    except Exception:  # noqa: BLE001 — fail CLOSED: unreadable = not a publisher
        return False


def _vault():
    from neo.core import vault  # lazy: the vault pulls in crypto + creds paths
    return vault


def signing_key_entry() -> dict | None:
    """The REDACTED org-owned vault entry holding the signing key, or None."""
    try:
        from neo.release import keystore
        return keystore.find_entry(key_label())
    except Exception:  # noqa: BLE001
        return None


def check_gates() -> dict:
    """Raise GateError unless this instance may publish. Returns the entry."""
    if not publisher_enabled():
        raise GateError("publisher_enabled is off for this org (Settings > Org)")
    e = signing_key_entry()
    if e is None:
        raise GateError("no signing key in the vault; generate one in "
                        "Settings > Releases > Signing key")
    return e


# ---------------------------------------------------------------- jobs

def _write_job(job_id: str, data: dict) -> None:
    d = jobs_dir()
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f".{job_id}.tmp"
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    os.replace(tmp, d / f"{job_id}.json")


def _job_dirs() -> list[Path]:
    """Where jobs are READ from: this process's own jobs dir, plus the shared
    one when this process fell back from it (the history root's jobs left
    there must not vanish from the Releases page)."""
    own = jobs_dir()
    dirs = [own]
    if not os.environ.get("NEO_PUBLISHER_JOBS", "").strip():
        shared = data_dir() / "publisher-jobs"
        if shared != own:
            dirs.append(shared)
    return dirs


def read_job(job_id: str) -> dict | None:
    if not JOB_RE.match(job_id or ""):
        return None
    for d in _job_dirs():
        try:
            return json.loads((d / f"{job_id}.json").read_text())
        except (OSError, ValueError):
            continue
    return None


def list_jobs(limit: int = 20) -> list[dict]:
    files = []
    for d in _job_dirs():
        try:
            files += [(p.stat().st_mtime, p) for p in d.glob("*.json")]
        except OSError:
            continue
    out = []
    for _m, p in sorted(files, key=lambda x: x[0], reverse=True)[:limit]:
        try:
            j = json.loads(p.read_text())
            j.setdefault("_mtime", int(p.stat().st_mtime))
            out.append(j)
        except (OSError, ValueError):
            continue
    return out


# ------------------------------------------------- status the page can trust
# (Avery: "The UI has to reflect what's going on at the back end.")

ACTIVE_STATES = ("queued", "running")
QUEUED_STUCK_S = 5 * 60
RUNNING_LIMIT_S = {"publish-stable": 5 * 60, "cut-beta": 150 * 60, "sync-desktop": 60 * 60}
_ID_STAMP_RE = re.compile(r"-(\d{8}T\d{6}Z)-")


class AlreadyRunning(GateError):
    """A job of the same action is still queued/running; refuse a second."""

    def __init__(self, job_id: str, action: str):
        super().__init__(f"a {action} job is already in progress ({job_id})")
        self.job_id = job_id
        self.action = action


def created_at(job: dict) -> int | None:
    """When the job was asked for: queued_at, else the UTC stamp in its id
    (run() rewrites the file without queued_at), else started_at."""
    if job.get("queued_at"):
        return int(job["queued_at"])
    m = _ID_STAMP_RE.search(str(job.get("id") or ""))
    if m:
        import calendar
        return calendar.timegm(time.strptime(m.group(1), "%Y%m%dT%H%M%SZ"))
    return int(job["started_at"]) if job.get("started_at") else None


def _detach_job_dir(name: str) -> Path:
    """Where tools/detach.py keeps a job launched with ``--cwd jobs_dir()``:
    its own ``_job_dir`` decides, so the two can never disagree."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("_neo_detach", REPO / "tools" / "detach.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod._job_dir(jobs_dir(), name)


def _runner_alive(job_id: str) -> bool:
    """True while the detach runner for this job still has a live process."""
    jd = _detach_job_dir(f"neo-{job_id}")
    try:
        if (jd / "DONE").exists():
            return False
        d = json.loads((jd / "job.json").read_text())
    except (OSError, ValueError):
        return False
    if d.get("state") == "queued":
        return True  # still in the spool: not started, not dead either
    pid = d.get("runner_pid")
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except (OSError, ValueError):
        return False


def effective(job: dict, now: float | None = None) -> dict:
    """The job as it really is: a 'queued' that never started or a 'running'
    whose process is gone is reported as a failure, never as working."""
    j = dict(job)
    now = time.time() if now is None else now
    st = j.get("state")
    c = created_at(j)
    if st == "queued" and c and now - c > QUEUED_STUCK_S and not _runner_alive(str(j.get("id"))):
        j.update(state="failed", stuck="did_not_start",
                 error=f"Did not start: queued {int((now - c) // 60)} min ago and never "
                       "picked up by the job runner.")
    elif st == "running":
        s = j.get("started_at") or c
        lim = RUNNING_LIMIT_S.get(str(j.get("action")), 60 * 60)
        if s and now - s > lim and not _runner_alive(str(j.get("id"))):
            j.update(state="failed", stuck="stopped",
                     error="Stopped without finishing: the job process is gone and no "
                           "result was recorded.")
    return j


def _done_version(job: dict) -> str | None:
    r = job.get("result") if isinstance(job.get("result"), dict) else {}
    return job.get("version") or r.get("version") or (r.get("publish") or {}).get("version")


def annotate(jobs: list[dict], now: float | None = None) -> list[dict]:
    """Effective state, newest first by creation, plus for each job:
    ``current`` (newest of its action) and, for a failure that a later
    successful job of the same action fixed, ``superseded_by``."""
    js = [effective(j, now) for j in jobs]
    js.sort(key=lambda j: created_at(j) or j.get("_mtime") or 0, reverse=True)
    seen: set = set()
    for j in js:
        a = j.get("action")
        j["current"] = a not in seen
        seen.add(a)
    for i, j in enumerate(js):
        if j.get("state") in ("failed", "refused"):
            # js[:i] is newer; walk it from just-after this job forwards.
            fix = next((k for k in reversed(js[:i]) if k.get("action") == j.get("action")
                        and k.get("state") == "done"), None)
            if fix:
                j["superseded"] = True
                j["superseded_by"] = {"job": fix.get("id"), "version": _done_version(fix),
                                      "finished_at": fix.get("finished_at")}
    return js


def active_job(action: str) -> dict | None:
    for j in list_jobs(limit=50):
        if j.get("action") == action:
            e = effective(j)
            if e.get("state") in ACTIVE_STATES:
                return e
    return None


def new_job_id(action: str) -> str:
    return f"{action}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{os.getpid()}"


def _run_cli(args: list[str], timeout: int = 1800) -> dict:
    p = subprocess.run([sys.executable, str(CLI), *args], capture_output=True,
                       text=True, timeout=timeout, cwd=str(REPO))
    try:
        body = json.loads(p.stdout.strip().splitlines()[-1]) if p.stdout.strip() else {}
    except ValueError:
        body = {}
    if not body:
        # The CLI prints indented JSON; fall back to parsing all of stdout.
        try:
            body = json.loads(p.stdout)
        except ValueError:
            body = {"raw": p.stdout[-2000:]}
    return {"rc": p.returncode, "result": body, "stderr": p.stderr[-2000:]}


def bootstrap_feed_url() -> str | None:
    """https://<feed host>/api/neo/feed from THIS publisher's own config
    (NEO_FEED_HOST / org key domain_feed_host), or None when none is set —
    then no one-line installer is emitted (there is nothing to point curl at)."""
    try:
        from neo.core import public_urls  # noqa: WPS433
        from neo.release import bootstrap

        host = public_urls.feed_host()
        return bootstrap.feed_url_for_host(host) if host else None
    except Exception:  # noqa: BLE001 — a bad host never blocks the release itself
        return None


def _bootstrap_args() -> list[str]:
    url = bootstrap_feed_url()
    return ["--bootstrap-feed-url", url] if url else []


# ---------------------------------------------------------------- desktop

DESKTOP_SCRIPT = "tools/publish_desktop.sh"
# What the neutral build is made of: a change to any of these is a new build.
_DESKTOP_INPUTS = ("desktop", DESKTOP_SCRIPT, "tools/leakgate.sh",
                   "neo/release/desktop_sign.py")
_SIGN_ENV = ("NEO_DESKTOP_SIGN", "NEO_DESKTOP_NOTARIZE")
DESKTOP_TIMEOUT = 3600
# Path of the ed25519 private key that signs the app's update list
# (manifest.json). Not the release feed's key, and not Apple's.
UPDATE_KEY = "NEO_DESKTOP_SIGNING_KEY"
_ED25519_PUBLIC = bytes.fromhex("302a300506032b6570032100")  # how its DER form starts


def desktop_enabled() -> bool:
    return (os.environ.get("NEO_RELEASE_DESKTOP") or "").strip().lower() not in (
        "off", "0", "false", "no")


# The publisher runs as ROOT (neo-web is User=root) against a checkout owned
# by `echo`, so git's dubious-ownership check failed every call with rc 128 and
# desktop_cache_key reported it as "desktop is not in commit <sha>"
# (cut-beta-20261210T230858Z-1362925, after the repo checkout changed owner).
# `-c safe.directory=*` applies to this child only and writes no config; `*`
# because a unit may have no HOME, so a ~/.gitconfig entry is never read
# (same fix as tools/disk_reaper.py).
GIT = ("git", "-c", "safe.directory=*")

# What git says when the commit exists but the path does not.
_MISSING_PATH = ("does not exist in", "exists on disk, but not in")


def _git(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run([*GIT, "-C", str(REPO), *args], capture_output=True,
                          text=True, timeout=timeout)


def desktop_cache_key(sha: str) -> str:
    parts = []
    for path in _DESKTOP_INPUTS:
        r = _git("rev-parse", f"{sha}:{path}")
        if r.returncode != 0:
            err = r.stderr or ""
            if any(m in err for m in _MISSING_PATH):
                raise DesktopBuildError(f"{path} is not in commit {sha[:12]}")
            raise DesktopBuildError(f"git rev-parse {sha[:12]}:{path} failed "
                                    f"rc={r.returncode}: " + _tail(err or r.stdout))
        parts.append(f"{path}={r.stdout.strip()}")
    parts += [f"{k}={(os.environ.get(k) or '').strip().lower()}" for k in _SIGN_ENV]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:24]


def _tail(text: str, n: int = 6) -> str:
    return " | ".join((text or "").strip().splitlines()[-n:])[-600:]


def _desktop_env(extra: dict[str, str] | None = None, *,
                 neutral: bool = False) -> dict[str, str]:
    """Env for publish_desktop.sh run from the git-archive copy.

    The leak roster is git-IGNORED, so the archive never contains it and the
    script's --require-roster gate looked for it in the copy and refused
    ("NO ROSTER", cut-beta-20261121T043121Z-465068). The
    cut only passed because desktop/ was unchanged and the cached build was
    reused. Point the gate at THIS checkout's installed roster; an explicit
    NEO_LEAK_ROSTER still wins, and no roster still refuses."""
    env = dict(os.environ)
    if not (env.get("NEO_LEAK_ROSTER") or "").strip():
        live = REPO / "neo" / "release" / "leak_roster.txt"
        if live.is_file():
            env["NEO_LEAK_ROSTER"] = str(live)
    # What a release leaves out must not go missing from this server's own copy,
    # which may still serve Macs that need the Echo files.
    if neutral and (v := os.environ.get("NEO_RELEASE_DESKTOP_LEGACY_ECHO", "").strip()):
        env["NEO_DESKTOP_LEGACY_ECHO"] = v
    env.update(extra or {})
    # Building is not publishing: with an update key pinned the build is left
    # unsigned for neo.release.desktop_publish. No key: this changes nothing.
    env["NEO_DESKTOP_BUILD_ONLY"] = "1"
    return env


ALLOW_UNSIGNED_MAC = "NEO_RELEASE_ALLOW_UNSIGNED_MAC"
_MAC_TUNNEL = "Neo.app/Contents/Resources/app/vendor/cloudflared"
# app archive suffix: (its file in desktop/vendor-cache, where the app holds it,
# the first bytes of a real one, the Mac download of the same app)
_TUNNELS = {
    "arm64": ("cloudflared-darwin-arm64", _MAC_TUNNEL,
              b"\xcf\xfa\xed\xfe\x0c\x00\x00\x01", "Neo-mac-AppleSilicon.zip"),
    "x64": ("cloudflared-darwin-amd64", _MAC_TUNNEL,
            b"\xcf\xfa\xed\xfe\x07\x00\x00\x01", "Neo-mac-Intel.zip"),
    "win-x64": ("cloudflared-windows-amd64.exe", "Neo/resources/app/vendor/cloudflared.exe",
                b"MZ", None),
}


def _allow_unsigned_mac() -> bool:
    return os.environ.get(ALLOW_UNSIGNED_MAC) == "1"


def _starts_with(path: Path, magic: bytes) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(len(magic)) == magic
    except OSError:
        return False


def _is_pinned(path: Path) -> bool:
    """The exact tunnel program tools/cloudflared.sha256 names."""
    try:
        pins = dict(reversed(line.split()[:2]) for line in
                    (REPO / "tools" / "cloudflared.sha256").read_text().splitlines()
                    if line.strip() and not line.startswith("#"))
        return hashlib.sha256(path.read_bytes()).hexdigest() == pins.get(path.name)
    except (OSError, ValueError):
        return False


def _nsis_dirs() -> list[str]:
    """Where publish_desktop.sh looks for makensis, in its order."""
    homes = [os.environ.get("HOME") or ""]
    for user in ("root", os.environ.get("NEO_USER") or "neo"):
        try:
            homes.append(pwd.getpwnam(user).pw_dir)
        except KeyError:
            pass
    return [f"{h}/.cache/electron-builder/nsis" for h in dict.fromkeys(homes) if h]


def _desktop_tools_missing() -> list[str]:
    """What a complete release build needs and this machine lacks, each with
    where to put it."""
    from neo.release import desktop_sign
    missing = []
    vc = REPO / "desktop" / "vendor-cache"
    for name, _, magic, _ in _TUNNELS.values():
        if not _starts_with(vc / name, magic):
            missing.append(f"the tunnel program {name} (missing, or not a program for "
                           f"that system): put it in {vc}")
        elif not _is_pinned(vc / name):
            missing.append(f"the tunnel program {name} in the version that "
                           f"tools/cloudflared.sha256 names: the one in {vc} is another")
    nsis = _nsis_dirs()
    if not any(os.access(c, os.X_OK) for d in nsis
               for c in glob.glob(f"{glob.escape(d)}/nsis-*/linux/makensis")):
        missing.append("makensis, which makes the Windows installer: put it at "
                       f"{(nsis or ['~/.cache/electron-builder/nsis'])[0]}"
                       "/nsis-<version>/linux/makensis")
    try:
        mode = desktop_sign.mode()
        if mode == "off" or (mode != "developer-id" and not _allow_unsigned_mac()):
            missing.append(f"Mac signing (NEO_DESKTOP_SIGN is {mode}): set "
                           "NEO_DESKTOP_SIGN=developer-id with the certificate files")
        if mode != "off" and not desktop_sign.rcodesign_path():
            missing.append("rcodesign, which signs the Mac apps: put it at "
                           f"{desktop_sign.DEFAULT_RCODESIGN} or set NEO_RCODESIGN to its path")
        else:
            desktop_sign.plan()
    except desktop_sign.SignError as e:
        missing.append(f"Mac signing: {e}")
    return missing


def _archive_tunnel_ok(path: Path, inside: str, magic: bytes) -> bool:
    """Is a real tunnel program at ``inside``? Reads a .tgz to its end, so a
    cut-off file fails too."""
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as z, z.open(inside) as f:
            return f.read(len(magic)) == magic
    found = False
    with tarfile.open(path, "r:gz") as t:
        for m in t:
            if m.isfile() and m.name.removeprefix("./") == inside:
                found = t.extractfile(m).read(len(magic)) == magic
    return found


def _desktop_info(d: Path, name: str) -> dict:
    try:
        v = json.loads((d / name).read_text())
    except (OSError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def _desktop_gaps(d: Path, *, neutral: bool) -> list[str]:
    """What a finished desktop build lacks; empty means complete."""
    gaps = []
    ver = str(_desktop_info(d, "manifest.json").get("version") or "")
    if not re.fullmatch(r"[0-9A-Za-z.+-]+", ver):
        return ["manifest.json with a version"]
    if not _starts_with(d / "Neo-Setup.exe", b"MZ"):
        gaps.append("Neo-Setup.exe")
    for suffix, (_, inside, magic, mac_zip) in _TUNNELS.items():
        for name in filter(None, (f"Neo-{ver}-{suffix}.tgz", mac_zip)):
            if not (d / name).is_file():
                gaps.append(name)
                continue
            try:
                ok = _archive_tunnel_ok(d / name, inside, magic)
            except (OSError, EOFError, KeyError, RuntimeError, NotImplementedError,
                    tarfile.TarError, zipfile.BadZipFile, zlib.error):
                ok = False
            if not ok:
                gaps.append(f"the tunnel program inside {name}")
    signed = _desktop_info(d, "desktop-build.json").get("mac_signature")
    if neutral and signed != "developer-id" and not _allow_unsigned_mac():
        gaps.append(f"Developer ID signed Mac apps (these are: {signed or 'unsigned'})")
    return gaps


def _update_key_path_problem(env) -> str | None:
    """Why NEO_DESKTOP_SIGNING_KEY is not the path of a key file, or None. Never
    repeats the value: it may be the key itself."""
    v = env.get(UPDATE_KEY) or ""
    if not v or (os.path.isabs(v) and os.path.isfile(v) and os.access(v, os.R_OK)):
        return None
    return (f"{UPDATE_KEY} must be the full path of a key file this user can read "
            "(its value is not shown here)")


def _update_public_key(env) -> bytes | None:
    """The public half of the key that signs the app's update list, or None when
    no key is set. Raises DesktopBuildError where publish_desktop.sh would fail
    at its last step, or sign with a kind of key the app does not accept."""
    if problem := _update_key_path_problem(env):
        raise DesktopBuildError(problem)
    if not env.get(UPDATE_KEY):
        return None
    # -passin: a key with a password fails here instead of asking for it.
    r = subprocess.run(["openssl", "pkey", "-in", env[UPDATE_KEY], "-passin", "pass:",
                        "-pubout", "-outform", "DER"], capture_output=True, timeout=30)
    if r.returncode != 0 or not r.stdout.startswith(_ED25519_PUBLIC):
        raise DesktopBuildError(f"{UPDATE_KEY} is not an ed25519 private key without a password")
    return r.stdout


def _update_list_signed_by(d: Path, public: bytes) -> bool:
    with tempfile.TemporaryDirectory(prefix="neo-sig-") as t:
        pub, sig = Path(t) / "pub.der", Path(t) / "sig"
        pub.write_bytes(public)
        try:
            sig.write_bytes(base64.b64decode((d / "manifest.json.sig").read_bytes()))
        except (OSError, ValueError):
            return False
        return subprocess.run(
            ["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", str(pub), "-keyform", "DER",
             "-rawin", "-in", str(d / "manifest.json"), "-sigfile", str(sig)],
            capture_output=True, timeout=30).returncode == 0


def _commit_update_keys(sha: str) -> list[str]:
    """The update keys built into the apps of ``sha`` (raw, base64); usually
    none. Raises DesktopBuildError for a key file that is not a public key."""
    from neo.release import desktop_manifest
    with tempfile.TemporaryDirectory(prefix="neo-pins-") as t:
        for name in desktop_manifest.KEY_FILES:
            listed = _git("ls-tree", sha, "--", f"desktop/{name}")
            # A commit git does not know is reported by the build itself. What may
            # be released does not rest on this: desktop_publish.check decides.
            if listed.returncode != 0 or not listed.stdout.strip():
                continue
            if not listed.stdout.startswith("100"):
                raise DesktopBuildError(f"not started: desktop/{name} is not a plain file")
            r = _git("cat-file", "blob", f"{sha}:desktop/{name}")
            if r.returncode != 0:
                raise DesktopBuildError(f"not started: desktop/{name} cannot be read")
            (Path(t) / name).write_text(r.stdout)
        try:
            return desktop_manifest.pinned_keys(Path(t))
        except desktop_manifest.KeyFileError as e:
            raise DesktopBuildError(f"not started: desktop/{e}") from None


def _signed_by_a_pinned_key(d: Path, keys: list[str]) -> bool:
    return any(_update_list_signed_by(d, _ED25519_PUBLIC + base64.b64decode(k)) for k in keys)


def _made_with_these_settings(d: Path, env, public: bytes | None, keys: list[str]) -> bool:
    """Does the stored build ``d`` have the Echo-named files and the update
    signature this run asks for? The build's key covers neither."""
    from neo.release import desktop_manifest
    if any(d.glob("Echo*")) != desktop_manifest.legacy_from_env(env):
        return False
    if keys:
        # Signed elsewhere, or still waiting for that: kept, because a new
        # build has other bytes and would need another signature.
        # desktop_publish.check decides whether it may be published.
        if _desktop_info(d, "manifest.json").get(desktop_manifest.KEYS_FIELD) != keys:
            return False
        return public is None or _signed_by_a_pinned_key(d, keys)
    if public is None:
        return not (d / "manifest.json.sig").exists()
    return _update_list_signed_by(d, public)


def _desktop_ready(sha: str, *, neutral: bool = True, cache_suffix: str = "",
                   env_extra: dict[str, str] | None = None) -> tuple[Path, bool]:
    """Where the build of ``sha`` is stored, and whether a complete one made with
    today's settings is there already. Raises DesktopBuildError when there is
    none and this machine cannot make one."""
    key = desktop_cache_key(sha) + (f"-{cache_suffix}" if cache_suffix else "")
    final = out_dir() / ("desktop-cache" if neutral else "desktop-cache-stamped") / key
    env = _desktop_env(env_extra, neutral=neutral)
    public = _update_public_key(env)
    keys = _commit_update_keys(sha)
    # The key does not know which tools were installed, so a stored build is
    # checked again: an older version could store an incomplete one.
    if ((final / "manifest.json").is_file()
            and _made_with_these_settings(final, env, public, keys)
            and (not _desktop_gaps(final, neutral=neutral)
                 # a server's own copy may lack a part; signed, it is still the one to serve
                 or (not neutral and _signed_by_a_pinned_key(final, keys)))):
        return final, True
    if neutral and (missing := _desktop_tools_missing()):
        raise DesktopBuildError("not started, this machine lacks: " + "; ".join(missing))
    # publish_desktop.sh refuses this too, but as its last step. No signing key
    # here is fine: the build then waits for a signature made elsewhere.
    if keys and public is not None and base64.b64encode(
            public[len(_ED25519_PUBLIC):]).decode() not in keys:
        raise DesktopBuildError(f"not started: {UPDATE_KEY} is not one of the update keys "
                                "built into this commit's apps")
    return final, False


def _mac_warning(d: Path) -> str | None:
    """What the release output must say about the Mac apps in ``d``."""
    info = _desktop_info(d, "desktop-build.json")
    if not info:
        return None
    if info.get("mac_signature") != "developer-id":
        return (f"WARNING: the Mac apps are NOT Developer ID signed "
                f"({ALLOW_UNSIGNED_MAC}=1). For a rehearsal only, do not publish.")
    if not info.get("mac_notarized"):
        return ("WARNING: the Mac apps are signed but not notarized by Apple "
                "(NEO_DESKTOP_NOTARIZE is off).")
    return None


def build_desktop(sha: str, *, neutral: bool = True, cache_suffix: str = "",
                  env_extra: dict[str, str] | None = None) -> tuple[Path, bool]:
    """The neutral desktop build for ``sha``: (dir, reused). Raises
    DesktopBuildError on any failure; never returns a half-built dir, and
    never a neutral build that lacks a part (_desktop_gaps).

    ``neutral=False`` is the publisher's own served copy (desktop_local):
    stamped with this server's origin from ``env_extra``, cached apart from
    the neutral builds under ``cache_suffix`` so neither evicts the other.
    A tool missing there only warns, and the result is not reused."""
    final, reused = _desktop_ready(sha, neutral=neutral, cache_suffix=cache_suffix,
                                   env_extra=env_extra)
    if reused:
        return final, True
    root, key = final.parent, final.name
    root.mkdir(parents=True, exist_ok=True)
    partial = root / f"{key}.partial"
    shutil.rmtree(partial, ignore_errors=True)
    with tempfile.TemporaryDirectory(prefix="neo-desktop-src-", dir=str(root)) as t:
        src = Path(t)
        arch = subprocess.run([*GIT, "-C", str(REPO), "archive", "--format=tar", sha,
                               "desktop", "tools", "neo"], capture_output=True, timeout=300)
        if arch.returncode != 0:
            raise DesktopBuildError("git archive: " + _tail(arch.stderr.decode(errors="replace")))
        untar = subprocess.run(["tar", "-x", "-C", str(src)], input=arch.stdout,
                               capture_output=True, timeout=300)
        if untar.returncode != 0:
            raise DesktopBuildError("untar: " + _tail(untar.stderr.decode(errors="replace")))
        # Untracked build inputs live beside the checkout's desktop/: the
        # cloudflared binaries bundled into the app.
        vc = REPO / "desktop" / "vendor-cache"
        if vc.is_dir():
            (src / "desktop" / "vendor-cache").symlink_to(vc)
        # The build tools are NOT taken from the checkout's node_modules: the
        # script installs them itself from the commit's package-lock.json.
        env = _desktop_env(env_extra, neutral=neutral)
        try:
            flags = ["--neutral"] if neutral else []
            p = subprocess.run(["bash", str(src / DESKTOP_SCRIPT), *flags,
                                "--out", str(partial)], capture_output=True, text=True,
                               timeout=DESKTOP_TIMEOUT, cwd=str(src),
                               env=env)
        except subprocess.TimeoutExpired as e:
            raise DesktopBuildError(f"timed out after {DESKTOP_TIMEOUT}s") from e
        if p.returncode != 0:
            shutil.rmtree(partial, ignore_errors=True)
            said = p.stderr or p.stdout
            if env.get(UPDATE_KEY):  # openssl names the key file it could not use
                said = said.replace(env[UPDATE_KEY], f"<{UPDATE_KEY}>")
            raise DesktopBuildError(f"publish_desktop.sh rc={p.returncode}: " + _tail(said))
    if not (partial / "manifest.json").is_file():
        shutil.rmtree(partial, ignore_errors=True)
        raise DesktopBuildError("publish_desktop.sh exited 0 but wrote no manifest.json")
    if gaps := _desktop_gaps(partial, neutral=neutral):
        if neutral:
            shutil.rmtree(partial, ignore_errors=True)
            raise DesktopBuildError("the finished build is incomplete, it lacks: "
                                    + "; ".join(gaps))
        print("WARN: this desktop build lacks: " + "; ".join(gaps), file=sys.stderr)
    shutil.rmtree(final, ignore_errors=True)
    os.replace(partial, final)
    # Keep the two newest builds; each is a few hundred MB.
    olds = sorted((d for d in root.iterdir() if d.is_dir() and not d.name.endswith(".partial")
                   and not d.name.startswith("neo-desktop-src-")),
                  key=lambda d: d.stat().st_mtime, reverse=True)[2:]
    for d in olds:
        shutil.rmtree(d, ignore_errors=True)
    return final, False


INSTALLED_TEST = "neo/web/tests/test_installed_neo_e2e.py"
INSTALLED_TEST_TIMEOUT = 90 * 60


def _running_release_sha() -> str | None:
    """The commit customers run today (stable, else beta), when this checkout
    has it: the installed test then upgrades FROM it with ITS updater."""
    for ch in ("stable", "beta"):
        try:
            d = json.loads((feed_dir() / "v1" / "channels" / f"{ch}.json").read_text())
            sha = str((d.get("manifest") or {}).get("source_sha") or "")
        except (OSError, ValueError, AttributeError):
            continue
        if SHA_RE.match(sha) and _git("cat-file", "-e", f"{sha}^{{commit}}").returncode == 0:
            return sha
    return None


def installed_test(sha: str) -> dict:
    """Install the package built from ``sha`` on a throwaway box, ship a change
    through Approve & ship on it and update it. Every release needs this:
    production moved to the packaged install while every suite ran
    in a git checkout, and Approve & ship was broken there.

    Raises InstalledTestError unless tests ran and all passed."""
    started = time.time()
    old = _running_release_sha()
    with tempfile.TemporaryDirectory(prefix="neo-it-") as t:
        tree = Path(t) / "src"
        for cmd in (["clone", "-q", "--no-checkout", str(REPO), str(tree)],
                    ["-C", str(tree), "checkout", "-q", "-B", "installed-test", sha]):
            r = subprocess.run([*GIT, *cmd], capture_output=True, text=True, timeout=600)
            if r.returncode != 0:
                raise InstalledTestError("could not check out the release: "
                                         + _tail(r.stderr))
        if not (tree / INSTALLED_TEST).is_file():
            raise InstalledTestError(f"{INSTALLED_TEST} is not in this commit")
        (Path(t) / "home").mkdir()
        # Nothing of this server's own settings or credentials reaches it.
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
               "HOME": str(Path(t) / "home"), "TMPDIR": t, "VULCAN_ENV": "test",
               "NEO_ALLOW_ANY_BRANCH": "1", "PYTHONPATH": str(tree),
               "NEO_INSTALLED_TEST_WEB": "1"}
        if old:
            env["NEO_INSTALLED_TEST_FROM"] = old
        try:
            p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                "-rfEs", INSTALLED_TEST], cwd=str(tree), env=env,
                               capture_output=True, text=True, timeout=INSTALLED_TEST_TIMEOUT)
        except subprocess.TimeoutExpired as e:
            raise InstalledTestError(f"timed out after {INSTALLED_TEST_TIMEOUT // 60} minutes") from e
    passed = re.search(r"(\d+) passed", p.stdout or "")
    if p.returncode != 0 or not passed:
        raise InstalledTestError(_tail(p.stdout or p.stderr) or f"rc={p.returncode}")
    skipped = re.search(r"(\d+) skipped", p.stdout)
    return {"passed": int(passed[1]), "skipped": int(skipped[1]) if skipped else 0,
            "upgraded_from": old, "seconds": int(time.time() - started)}


def _follow_desktop(job: dict, by: str, via: str | None) -> None:
    """After a successful publish-stable: queue the job that moves THIS
    server's served desktop app to stable's (neo.release.desktop_local).
    Whatever happens is recorded on the publish job; nothing here can fail
    or roll back the publish."""
    if not desktop_enabled():
        job["desktop_local"] = {"state": "skipped", "reason": "NEO_RELEASE_DESKTOP=off"}
        return
    try:
        started = launch_detached("sync-desktop", by=by, via=via, parent=job["id"])
        job["desktop_local"] = {"state": "queued", "job": started["job"]}
    except AlreadyRunning as e:
        job["desktop_local"] = {"state": "already_running", "job": e.job_id}
    except Exception as e:  # noqa: BLE001 — recorded and shown, never fatal
        job["desktop_local"] = {"state": "failed",
                                "error": f"could not start the desktop update: {e}"[:300]}


def _report_to_parent(parent: str | None, own_id: str, result: dict) -> None:
    if not parent:
        return
    pj = read_job(parent)
    if pj is None:
        return
    pj["desktop_local"] = {"job": own_id, **{k: result.get(k) for k in (
        "state", "reason", "error", "from", "to", "served", "stable",
        "build", "manifest_sha256") if result.get(k)}}
    _write_job(parent, pj)


def _key_change(sha: str) -> list[str] | None:
    """The keys that may sign the update list of ``sha`` (None: no earlier app
    cares). Refuses keys the last release's apps would be stranded by."""
    from neo.release import key_change
    try:
        return key_change.check(feed_dir(), "beta", _commit_update_keys(sha))
    except key_change.KeyChangeError as e:
        raise GateError(f"nothing released: {e}") from None


def _own_copy_to_sign(job: dict, desk: Path) -> dict | None:
    """Build this server's own copy now, so that one visit signs both lists. The
    sync after Publish to stable finds it by the same commit and settings; if
    anything differs by then it builds again and asks again, as it always did.
    Trouble here is noted and never holds up the release."""
    from neo.release import desktop_local, desktop_publish
    try:
        if not desktop_local.newer(_desktop_info(desk, "manifest.json").get("version"),
                                   desktop_local.served_version()):
            return None
        own = desktop_local.build_stamped(job["sha"], wait=False)
        try:
            desktop_publish.check(own, desktop_local.served_dir())
            return None
        except desktop_publish.SignatureNeeded:
            info = desktop_publish.describe(own)
            # The apps this server's devices already run must know the key too.
            old = desktop_publish.held_keys(desktop_local.served_dir())[1]
            if old:
                new = desktop_publish._keys(desktop_publish._load(own)[1])
                info["sign_with"] = [desktop_publish.fingerprint(k) for k in new if k in old]
                if not info["sign_with"]:
                    raise desktop_publish.PublishError(
                        "this server's own copy shares no update key with the apps it serves now, "
                        "so no signature would make them take it")
            job["desktop"]["waiting_own"] = info
            return info
    except Exception as e:  # noqa: BLE001
        job["desktop"]["own_copy_error"] = f"{type(e).__name__}: {e}"[:300]
        return None


def _waits_for_signature(job: dict, desk: Path, signers: list[str] | None) -> dict | None:
    """None when ``desk`` may be released. Otherwise the job, ended: its apps
    have an update key built in and nobody has validly signed the update list
    with one of ``signers`` (_key_change)."""
    from neo.release import desktop_publish, key_change
    if not (desk / desktop_publish.MANIFEST).is_file():
        return None  # no app list at all: the release tool refuses it, as before
    try:
        signed = desktop_publish.check(desk)
        if signers is None or signed.get("signer") in map(desktop_publish.fingerprint, signers):
            return None
        raise desktop_publish.PublishError("it must be signed with a key the last release's apps "
                                           f"hold: {key_change.names(signers)}")
    except desktop_publish.SignatureNeeded:
        info = desktop_publish.describe(desk)
        job["desktop"]["waiting"] = info
        _write_job(job["id"], job)  # what to sign is on record before the second build
        own = _own_copy_to_sign(job, desk)
        error = ("nothing released: the desktop app is built and waits for its signature "
                 f"(build {info['build']}, manifest sha256 {info['manifest_sha256']}). Sign its "
                 "manifest.json" + (f" with the key {key_change.names(signers)}" if signers else "")
                 + ", attach the signature, then start this again")
        if own:
            error += (". This server's own copy can be signed in the same visit "
                      f"(build {own['build']}, manifest sha256 {own['manifest_sha256']}"
                      + (f", key {' or '.join(own['sign_with'])}" if own.get("sign_with") else "")
                      + "). Its devices get it once this release is on stable")
        job.update(state="refused", error=error)
    except desktop_publish.PublishError as e:
        job.update(state="failed", error=f"nothing released: the desktop app's update list: {e}")
    job["finished_at"] = int(time.time())
    _write_job(job["id"], job)
    return job


def _desktop_failed(job: dict, e: DesktopBuildError) -> dict:
    job.update(state="failed", error=f"desktop build failed: {e}"[:2000],
               desktop={"built": False}, finished_at=int(time.time()))
    _write_job(job["id"], job)
    return job


def run(action: str, *, sha: str | None = None, version: str | None = None,
        by: str = "", job_id: str | None = None, via: str | None = None,
        parent: str | None = None) -> dict:
    job_id = job_id or new_job_id(action)
    if not JOB_RE.match(job_id):
        raise GateError("bad job id")
    job = {"id": job_id, "action": action, "sha": sha, "version": version, "by": by,
           "state": "running", "started_at": int(time.time())}
    if via:
        # How it was started ("browser" / "neo task <N>"); old records lack it.
        job["via"] = via
    if parent:
        job["parent"] = parent
    _write_job(job_id, job)
    if action == "sync-desktop":
        return _run_sync_desktop(job, parent, sha=sha)
    try:
        check_gates()
        key = f"vault:{key_label()}"
        if action == "cut-beta":
            if not sha or not SHA_RE.match(sha):
                raise GateError("sha must be a 7-40 char hex commit id")
            signers = None
            if desktop_enabled():
                try:
                    _desktop_ready(sha)
                    signers = _key_change(sha)
                    # Signed elsewhere: build now and stop, rather than after
                    # the long test, which the run after the signing does.
                    if _commit_update_keys(sha) and not os.environ.get(UPDATE_KEY):
                        desk, reused = build_desktop(sha)
                        job["desktop"] = {"built": True, "reused": reused, "key": desk.name}
                        if ended := _waits_for_signature(job, desk, signers):
                            return ended
                except DesktopBuildError as e:
                    return _desktop_failed(job, e)
            try:
                job["installed_test"] = installed_test(sha)
            except InstalledTestError as e:
                job.update(state="failed", installed_test={"passed": 0},
                           error=f"installed test failed, nothing published: {e}"[:800],
                           finished_at=int(time.time()))
                _write_job(job_id, job)
                return job
            _write_job(job_id, job)
            desk_args: list[str] = []
            if desktop_enabled():
                try:
                    desk, reused = build_desktop(sha)
                except DesktopBuildError as e:
                    return _desktop_failed(job, e)
                job["desktop"] = {"built": True, "reused": reused, "key": desk.name}
                if warning := _mac_warning(desk):
                    job["desktop"]["warning"] = warning
                if ended := _waits_for_signature(job, desk, signers):
                    return ended
                _write_job(job_id, job)
                desk_args = ["--desktop", str(desk)]
                # The package lists the apps and the feed holds them; "package"
                # puts them inside it again (tools/neo_release.py).
                if os.environ.get("NEO_RELEASE_DESKTOP_FILES", "").strip().lower() == "package":
                    desk_args.append("--desktop-in-package")
            else:
                job["desktop"] = {"built": False, "skipped": "NEO_RELEASE_DESKTOP=off"}
            # The publisher keeps both hard gates: a release with no web UI
            # fails, and a missing roster refuses (never the self-build default).
            r = _run_cli(["cut-beta", "--repo", str(REPO), "--ref", sha,
                          "--spa", "build", "--require-roster",
                          "--key", key, "--out", str(out_dir()),
                          "--feed", str(feed_dir()), "--by", by or "unknown",
                          *desk_args, *_bootstrap_args()])
        elif action == "publish-stable":
            if not version:
                raise GateError("version is required")
            r = _run_cli(["publish", "--version", version, "--channel", "stable",
                          "--key", key, "--artifacts", str(out_dir()),
                          "--feed", str(feed_dir()), "--by", by or "unknown",
                          *_bootstrap_args()])
        else:
            raise GateError(f"unknown action {action!r}")
        job.update(state="done" if r["rc"] == 0 else "failed", rc=r["rc"],
                   result=r["result"], error=None if r["rc"] == 0 else
                   (r["result"].get("error") if isinstance(r["result"], dict) else None)
                   or r["stderr"][-500:])
        if action == "publish-stable" and job["state"] == "done":
            _follow_desktop(job, by, via)
    except GateError as e:
        job.update(state="refused", error=str(e))
    except Exception as e:  # noqa: BLE001 — recorded, never a traceback with paths
        job.update(state="failed", error=f"{type(e).__name__}: {e}"[:500])
    job["finished_at"] = int(time.time())
    _write_job(job_id, job)
    return job


def _run_sync_desktop(job: dict, parent: str | None, sha: str | None = None) -> dict:
    """The sync-desktop action: no signing key or feed write involved (it
    only reads stable and writes this server's static dir), so the publisher
    gates are not re-checked here; the route that starts it checks them."""
    from neo.release import desktop_local
    try:
        if sha and not SHA_RE.match(sha):
            raise ValueError(f"bad commit sha {sha!r}")
        r = desktop_local.sync(sha=sha)
    except Exception as e:  # noqa: BLE001 — recorded, never a traceback
        r = {"state": "failed", "error": f"{type(e).__name__}: {e}"[:500]}
    job.update(state="failed" if r.get("state") == "failed" else "done",
               result=r, desktop_local=r, error=r.get("error"))
    job["finished_at"] = int(time.time())
    _write_job(job["id"], job)
    try:
        _report_to_parent(parent, job["id"], r)
    except Exception:  # noqa: BLE001 — the parent note is best effort
        pass
    return job


# The settings a background job gets, so that it does what the same job run by
# hand does. Paths to key and certificate files, never their contents: detach.py
# saves these to disk. test_release_job_start.py fails on a setting the release
# code reads that is not here.
JOB_ENV = (
    "PATH", "HOME", "LANG", "USER", "NEO_USER", "NEO_DATA", "NEO_HOME", "NEO_ENV_FILE",
    "NEO_USER_DATA_DIR", "NEO_FEED_DIR", "NEO_RELEASE_OUT", "NEO_PUBLISHER_JOBS",
    "NEO_SIGNING_KEY_LABEL", "NEO_PUBLISHER_KEYRING", "NEO_LEAK_ROSTER",
    "NEO_FEED_HOST", "NEO_POINTER_TTL_DAYS",
    # the desktop app build
    "NEO_RELEASE_DESKTOP", ALLOW_UNSIGNED_MAC, "NEO_RELEASE_DESKTOP_FILES",
    "NEO_DESKTOP_SIGN", "NEO_DESKTOP_P12_FILE", "NEO_DESKTOP_P12_PASSWORD_FILE",
    "NEO_DESKTOP_NOTARIZE", "NEO_DESKTOP_NOTARY_API_KEY", "NEO_DESKTOP_NOTARY_WAIT_SECS",
    "NEO_RCODESIGN", "NEO_DESKTOP_LEGACY_ECHO", UPDATE_KEY,
    "NEO_DESKTOP_UPDATE_KEY_CHANGE", "NEO_RELEASE_DESKTOP_LEGACY_ECHO",
    "NEO_STATE_DB", "NEO_CREDS_DIR",
    "NEO_DETACH_SPOOL", "NEO_DETACH_NO_CRON", "NEO_JOBS_DIR",
    # the publisher's own served desktop copy (desktop_local)
    "NEO_DESKTOP_STATIC_DIR", "NEO_PUBLIC_BASE_URL", "VULCAN_PUBLIC_URL",
    "VULCAN_PUBLIC_URL_ALIASES", "NEO_DESKTOP_REG_VENDOR",
    "NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES",
)


def launch_detached(action: str, *, sha: str | None = None, version: str | None = None,
                    by: str = "", via: str | None = None, parent: str | None = None) -> dict:
    """Start the job via tools/detach.py (survives the request and restarts).

    The detached job gets a SCRUBBED environment: the web process's env may
    hold secrets and detach.py snapshots its env to disk.
    """
    import fcntl
    # Before anything is saved: detach.py writes the job's environment to disk,
    # and a key pasted in place of its path must not end up there.
    if desktop_enabled() and (problem := _update_key_path_problem(os.environ)):
        raise GateError(problem)
    jobs_dir().mkdir(parents=True, exist_ok=True)
    # Check-then-create under a lock: two taps a few seconds apart queued two
    # publishes. A second job of the same action is refused.
    with open(jobs_dir() / ".launch.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cur = active_job(action)
        if cur:
            raise AlreadyRunning(str(cur.get("id")), action)
        job_id = new_job_id(action)
        queued = {"id": job_id, "action": action, "sha": sha, "version": version,
                  "by": by, "state": "queued", "queued_at": int(time.time())}
        if via:
            queued["via"] = via
        if parent:
            queued["parent"] = parent
        _write_job(job_id, queued)
    argv = [sys.executable, "-m", "neo.release.job", action, "--job", job_id, "--by", by]
    if via:
        argv += ["--via", via]
    if sha:
        argv += ["--sha", sha]
    if version:
        argv += ["--version", version]
    if parent:
        argv += ["--parent", parent]
    env = {k: os.environ[k] for k in JOB_ENV if k in os.environ}
    if not desktop_enabled():
        env.pop(UPDATE_KEY, None)
    env["PYTHONPATH"] = str(REPO)
    if action == "publish-stable":
        # A publish takes about a second: start it now (detach's setsid path)
        # instead of waiting up to a minute for the cron spool. Cut-beta runs
        # for minutes and stays on cron so a service restart can't kill it.
        env["NEO_DETACH_NO_CRON"] = "1"
    elif action == "sync-desktop":
        # A build of up to an hour: on cron, even when started from inside a
        # publish-stable job (whose env carries NEO_DETACH_NO_CRON=1).
        env.pop("NEO_DETACH_NO_CRON", None)
    p = subprocess.run([sys.executable, str(REPO / "tools" / "detach.py"), "launch",
                        "--cwd", str(jobs_dir()), f"neo-{job_id}", "--", *argv],
                       capture_output=True, text=True, timeout=60, env=env, cwd=str(REPO))
    if p.returncode != 0:
        _write_job(job_id, {"id": job_id, "action": action, "state": "failed",
                            "error": "detach launch failed: " + (p.stderr or p.stdout)[-300:]})
        raise GateError("could not start the detached build job")
    return {"job": job_id, "state": "queued"}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="neo.release.job")
    ap.add_argument("action", choices=["cut-beta", "publish-stable", "sync-desktop"])
    ap.add_argument("--sha")
    ap.add_argument("--version")
    ap.add_argument("--by", default="")
    ap.add_argument("--job")
    ap.add_argument("--via")
    ap.add_argument("--parent")
    a = ap.parse_args(argv)
    job = run(a.action, sha=a.sha, version=a.version, by=a.by, job_id=a.job, via=a.via,
              parent=a.parent)
    out = {k: job.get(k) for k in ("id", "state", "error", "rc")}
    if warning := (job.get("desktop") or {}).get("warning"):
        out["warning"] = warning
    print(json.dumps(out))
    return 0 if job["state"] == "done" else 3


if __name__ == "__main__":
    sys.path.insert(0, str(REPO))
    raise SystemExit(main())
