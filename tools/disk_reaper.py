#!/usr/bin/env python3
"""Reclaim the disk a busy server fills with leftovers.

What grows without anyone wanting it kept, and so gets a retention here:

  * <service home>/echobot-selfmod: tools/selfmod_worktree.sh cuts a checkout
    per self-edit turn, and merged ones are easily forgotten.
  * /tmp/pytest-of-*: every promotion gate runs the suite TWICE (baseline +
    candidate) in detached worktrees; pytest's own keep-3 cleanup does not
    keep pace with frequent gates.
  * /tmp/echo-promote-{baseline,candidate}-<pid>: neo_promote.py removes
    these in a finally:, but a hard-killed run (out of memory, a timeout of
    the parent shell) leaves them behind.
  * ~/.claude/projects/**/*.jsonl: old session transcripts.
  * bw_*.jpg browser-run frames: the mp4 is the durable artifact, frames only
    exist for the scrubbable card.

A second disk is optional and OFF by default. Name a folder on it in neo.env
and cold data is moved there instead of staying (or being deleted):
    REAPER_OFFLOAD_ROOT=<folder for big idle workspaces>
    REAPER_TRANSCRIPT_OFFLOAD_ROOT=<folder for old transcripts>

Because the upload cap is large (1 GB, as long as there is free space),
it also has a PRESSURE pass for chat attachments: inert while the
workspaces volume has room, and under pressure it removes the oldest large
attachments of archived, then long-idle, threads -- never anything under 30
days old, never recordings, databases or logs -- logging each removal to
<NEO_DATA>/logs/attachment-reaper.jsonl. Plan it on a healthy box with
`--dry-run --assume-pressure`.

This reaper enforces the retention each of those should have had. Run it
from the neo-disk-reaper unit (unit("disk-reaper"); as root, so the journal
vacuum works) or by hand; everything it cannot delete it skips and reports
rather than failing, and --dry-run prints the plan without touching anything.

The unit ships in neo/install/units/optional/ and install.sh renders it; the
journald size cap is tools/journald-neo.conf, installed (as root) with
    sudo install -D tools/journald-neo.conf /etc/systemd/journald.conf.d/neo.conf
    sudo systemctl restart systemd-journald
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path


def _env_get(name, default=None, environ=None):
    """NEO_<x> first, legacy ECHO_<x> second (stdlib copy of neo.core.config.env_get)."""
    e = os.environ if environ is None else environ
    b = name[4:] if name.startswith("NEO_") else name[5:] if name.startswith("ECHO_") else name
    return e["NEO_" + b] if "NEO_" + b in e else e.get("ECHO_" + b, default)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # neo.core.paths
from neo.core import paths  # noqa: E402  (stdlib-only)

# The deployed code dir (NEO_HOME); state lives under NEO_DATA.
REPO = paths.home()

# Retention knobs. Hours/days, overridable per-deployment via env so a tight
# box can shorten them without a code change.
WORKTREE_IDLE_HOURS = float(os.environ.get("REAPER_WORKTREE_IDLE_HOURS", "24"))
TMP_AGE_HOURS = float(os.environ.get("REAPER_TMP_AGE_HOURS", "6"))
TRANSCRIPT_DAYS = float(os.environ.get("REAPER_TRANSCRIPT_DAYS", "14"))
FRAME_DAYS = float(os.environ.get("REAPER_FRAME_DAYS", "60"))
JOURNAL_MAX = os.environ.get("REAPER_JOURNAL_MAX", "500M")

# Large chat uploads (cap 1 GB, so uploads must be rotated). The web app records every upload over 25 MB in
# <workspace>/attachments/.large_uploads; ONLY files named in that ledger are
# ever rotated, so Neo's own recordings and receipts are never touched.
# Rotation = past UPLOAD_DAYS, or oldest-first while the total is over
# UPLOAD_MAX_GB.
UPLOAD_LEDGER = ".large_uploads"
UPLOAD_DAYS = float(os.environ.get("REAPER_UPLOAD_DAYS", "30"))
UPLOAD_MAX_GB = float(os.environ.get("REAPER_UPLOAD_MAX_GB", "50"))

# Pressure pass: large attachments are fine while there is free space.
# Does NOTHING while the workspaces volume has room. Under pressure -- free
# below the LARGER of PRESSURE_FREE_GB and PRESSURE_FREE_PCT -- it deletes the
# oldest large attachments of ARCHIVED/DELETED threads first, then of threads
# idle for PRESSURE_MIN_DAYS, until free space is back above the trigger plus
# PRESSURE_HEADROOM_GB. Keep the trigger above the space the web app always
# leaves free (Settings > Storage), so rotation starts before uploads are
# refused. Hard rules, not knobs: nothing younger than _PRESSURE_FLOOR_DAYS,
# no recordings, no databases, no logs, no thread the DB can't vouch for.
PRESSURE_FREE_GB = float(os.environ.get("REAPER_PRESSURE_FREE_GB", "30"))
PRESSURE_FREE_PCT = float(os.environ.get("REAPER_PRESSURE_FREE_PCT", "15"))
PRESSURE_HEADROOM_GB = float(os.environ.get("REAPER_PRESSURE_HEADROOM_GB", "10"))
PRESSURE_MIN_MB = float(os.environ.get("REAPER_PRESSURE_MIN_MB", "5"))
_PRESSURE_FLOOR_DAYS = 30.0   # never configurable below this
PRESSURE_MIN_DAYS = max(_PRESSURE_FLOOR_DAYS,
                        float(os.environ.get("REAPER_PRESSURE_MIN_DAYS", "30")))
STATE_DB = Path(paths.state_db_path())

# Offload: relocate cold-but-live workspaces onto a roomier volume instead of
# deleting them. A thread's workspace is its durable record — we must not reap
# it — but on a small root disk a dozen of them is the whole disk. When
# REAPER_OFFLOAD_ROOT names a folder on another disk, the workspace moves there
# and a symlink stays behind, so every reader still resolves the same path.
# Not set = off.
def _folder_from_env(name: str) -> Path | None:
    v = os.environ.get(name, "").strip()
    return Path(v) if v else None


OFFLOAD_ROOT = _folder_from_env("REAPER_OFFLOAD_ROOT")
OFFLOAD_MIN_MB = float(os.environ.get("REAPER_OFFLOAD_MIN_MB", "100"))
OFFLOAD_IDLE_HOURS = float(os.environ.get("REAPER_OFFLOAD_IDLE_HOURS", "24"))

# Same idea for transcripts past TRANSCRIPT_DAYS: with a folder on another disk,
# relocate instead of delete. An old session transcript is history the owner may
# still want, not debris -- deleting it is only the fallback for a server with
# nowhere else to put it.
TRANSCRIPT_OFFLOAD_ROOT = _folder_from_env("REAPER_TRANSCRIPT_OFFLOAD_ROOT")

TMP = Path("/tmp")


def _uniq_real(paths):
    """Each directory ONCE: a service home reached through a symlink must not
    be walked under both spellings, or everything would be reaped twice."""
    out, seen = [], set()
    for p in paths:
        key = os.path.realpath(p)
        if key not in seen:
            seen.add(key)
            out.append(Path(p))
    return out


# The service account's selfmod worktrees and Claude transcripts, plus the
# invoking user's own (root, when the unit runs it).
SELFMOD_ROOTS = _uniq_real([os.path.join(paths.service_home(), "echobot-selfmod"),
                            str(Path.home() / "echobot-selfmod")])
TRANSCRIPT_ROOTS = _uniq_real([os.path.join(paths.service_home(), ".claude", "projects"),
                               str(Path.home() / ".claude" / "projects")])
WORKSPACES = paths.workspace_base()
PRESSURE_LOG = Path(os.environ.get(
    "REAPER_PRESSURE_LOG", str(paths.data() / "logs" / "attachment-reaper.jsonl")))

# /tmp debris this repo's own tooling creates. Promotion worktrees embed the
# owning pid in the name — a LIVE pid means the run is still going, hands off.
_PROMOTE_RE = re.compile(r"^echo-promote-(?:baseline|candidate|catchup)-(\w+)$")
_TMP_GLOBS = ["pytest-of-*/pytest-*", "echo-promote-*", "smoke-share-*"]


# Every git call this reaper makes runs AS ROOT against a tree owned by the
# service user, so git's dubious-ownership check rejects it — and the systemd
# unit gives root no HOME, so a `safe.directory = <repo>` line sitting in
# root's ~/.gitconfig is never even read, and the whole worktree stage would skip
# itself ("cannot read deploy HEAD, skipping").
# Passing safe.directory on the command line applies to THIS child only — it
# writes no config — and `*` rather than a path list because the trees we ask
# about live in three places (the repo, <service home>/echobot-selfmod/*, and
# /tmp/echo-promote-*) and an enumeration would rot.
_GIT = ["git", "-c", "safe.directory=*"]


def _git_at(cwd: Path | str, *args: str) -> subprocess.CompletedProcess:
    """Run git in `cwd`, immune to ownership mismatch and a missing HOME."""
    return subprocess.run([*_GIT, "-C", str(cwd), *args],
                          capture_output=True, text=True, timeout=120, **_as_data_owner())


def _as_data_owner() -> dict:
    """git runs commands a repository's own settings name, and these repositories
    are the service user's. So root runs git as that user, never as itself."""
    apart = {"start_new_session": True, "stdin": subprocess.DEVNULL}  # not on an administrator's terminal
    if os.geteuid() != 0:
        return apart
    own = os.stat(paths.data())
    return {"user": own.st_uid, "group": own.st_gid, "extra_groups": [], **apart}


def _hand_over(p: Path, uid: int, gid: int) -> None:
    """Folders an earlier run made as root on the offload disk. Only root's own are
    entered: nobody else can put a link inside one of those."""
    st = p.lstat()
    if st.st_uid != 0 or not p.is_dir() or p.is_symlink():
        return
    for d in p.iterdir():
        _hand_over(d, uid, gid)
    os.lchown(p, uid, gid)


def _become_data_owner(prepare: bool = True) -> None:
    """Everything this reads, deletes or moves is in the service user's folders (its
    database too), where any name can be a link to somewhere else. So for good: not
    as root. ``prepare=False`` (a dry run) changes nothing on the offload disk."""
    if os.geteuid() != 0:
        return
    own = os.stat(paths.data())
    if own.st_uid == 0:
        return
    for root, ok in ((OFFLOAD_ROOT, _offload_dest_ok), (TRANSCRIPT_OFFLOAD_ROOT, _transcript_offload_dest_ok)):
        if root is None or not prepare:
            continue
        try:
            up = root.parent.stat() if root.parent.exists() else None
            if up and up.st_uid == 0 and not up.st_mode & 0o022 and ok():
                root.mkdir(exist_ok=True)
                _hand_over(root, own.st_uid, own.st_gid)
        except OSError as e:
            print(f"offload: {root} cannot be used ({e})")
    os.setgroups([])
    os.setgid(own.st_gid)
    os.setuid(own.st_uid)
    for roots in (SELFMOD_ROOTS, TRANSCRIPT_ROOTS):   # root's own home is not ours to read now
        roots[:] = [r for r in roots if os.access(r, os.R_OK | os.X_OK)]


def _open_plain(p: Path, flags: int):
    """Open a file in the service user's folders for writing, never through a link."""
    return os.fdopen(os.open(p, flags | os.O_WRONLY | os.O_NOFOLLOW, 0o644), "w")


def _git(*args: str) -> subprocess.CompletedProcess:
    return _git_at(REPO, *args)


def _age_hours(p: Path) -> float:
    try:
        return (time.time() - p.lstat().st_mtime) / 3600.0
    except OSError:
        return 0.0


def _du_bytes(p: Path) -> int:
    total = 0
    try:
        if p.is_file() or p.is_symlink():
            return p.lstat().st_size
        for f in p.rglob("*"):
            try:
                if f.is_file() and not f.is_symlink():
                    total += f.lstat().st_size
            except OSError:
                pass
    except OSError:
        pass
    return total


def _pid_alive(token: str) -> bool:
    """True when the name's pid token is a live process (unknown = alive)."""
    if not token.isdigit():
        return True  # can't tell — fail closed, same rule as worker liveness
    return Path("/proc", token).exists()


def reap_worktrees(dry_run: bool) -> int:
    """Remove selfmod worktrees that are MERGED, CLEAN, and idle.

    Unmerged work, dirty trees, and anything touched recently are kept —
    deleting an in-flight self-edit is far worse than the disk it costs.
    """
    freed = 0
    head = _git("rev-parse", "HEAD")
    if head.returncode != 0:
        # Say WHY. The bare version of this line ran unexplained for weeks.
        print(f"worktrees: cannot read deploy HEAD, skipping "
              f"({head.stderr.strip() or head.returncode})", file=sys.stderr)
        return 0
    for root in SELFMOD_ROOTS:
        if not root.is_dir():
            continue
        for d in sorted(root.iterdir()):
            if not d.is_dir():
                continue
            wt_head = _git_at(d, "rev-parse", "HEAD")
            if wt_head.returncode != 0:
                continue  # not a worktree we understand — leave it
            merged = _git("merge-base", "--is-ancestor",
                          wt_head.stdout.strip(), head.stdout.strip())
            if merged.returncode != 0:
                continue
            status = _git_at(d, "status", "--porcelain")
            if status.returncode != 0 or status.stdout.strip():
                continue  # dirty or unreadable — keep
            if _age_hours(d) < WORKTREE_IDLE_HOURS:
                continue
            size = _du_bytes(d)
            print(f"worktree: remove {d} ({size >> 20}MB, merged+clean)")
            if not dry_run:
                r = _git("worktree", "remove", str(d))
                if r.returncode != 0:
                    print(f"worktree: remove failed for {d}: {r.stderr.strip()}",
                          file=sys.stderr)
                    continue
            freed += size
    if not dry_run:
        _git("worktree", "prune")
    return freed


def reap_tmp(dry_run: bool) -> int:
    """Delete stale gate/test debris under /tmp.

    Age-gated AND, for promotion worktrees, pid-gated: a dir younger than
    TMP_AGE_HOURS or belonging to a live pid is a RUNNING gate, not debris.
    """
    freed = 0
    tmp = TMP
    for pattern in _TMP_GLOBS:
        for d in tmp.glob(pattern):
            if _age_hours(d) < TMP_AGE_HOURS:
                continue
            m = _PROMOTE_RE.match(d.name)
            if m and _pid_alive(m.group(1)):
                continue
            size = _du_bytes(d)
            print(f"tmp: remove {d} ({size >> 20}MB)")
            if not dry_run:
                # Promotion dirs are git worktrees — unregister, then rm.
                if m:
                    _git("worktree", "remove", "--force", str(d))
                try:
                    shutil.rmtree(d, ignore_errors=True)
                except OSError:
                    pass
                if d.exists():
                    continue  # couldn't delete (perms) — don't count it
            freed += size
    if not dry_run:
        _git("worktree", "prune")
    return freed


def _transcript_offload_dest_ok() -> bool:
    """Same guard as _offload_dest_ok, for the transcript relocation target --
    kept separate rather than shared so each offload target's test can mock
    its own destination without the two interfering."""
    if TRANSCRIPT_OFFLOAD_ROOT is None:
        return False
    try:
        if not TRANSCRIPT_OFFLOAD_ROOT.parent.exists():
            print(f"offload: {TRANSCRIPT_OFFLOAD_ROOT.parent} absent, skipping")
            return False
        if os.stat(TRANSCRIPT_OFFLOAD_ROOT.parent).st_dev == os.stat("/").st_dev:
            print("offload: transcript destination is on the root device, skipping")
            return False
    except OSError as exc:
        print(f"offload: cannot stat transcript destination ({exc}), skipping")
        return False
    return True


def _offloaded_before() -> bool:
    """Did an earlier run leave a workspace link to another folder?"""
    try:
        return any(p.is_symlink() for p in WORKSPACES.iterdir())
    except OSError:
        return False


def reap_transcripts(dry_run: bool) -> int:
    """Relocate transcripts past TRANSCRIPT_DAYS onto TRANSCRIPT_OFFLOAD_ROOT
    when a distinct volume is mounted there; otherwise delete them. One exception:
    a server that moved workspaces to another disk before, but no longer says where
    transcripts go, keeps them -- a lost setting must not turn moving into deleting."""
    freed = 0
    if TRANSCRIPT_OFFLOAD_ROOT is None and _offloaded_before():
        print("transcripts: kept. Workspaces were moved to another disk before, but "
              "REAPER_TRANSCRIPT_OFFLOAD_ROOT is not set (neo.env)")
        return 0
    cutoff = time.time() - TRANSCRIPT_DAYS * 86400
    offload_ok = _transcript_offload_dest_ok()
    for root in TRANSCRIPT_ROOTS:
        if not root.is_dir():
            continue
        for f in root.rglob("*.jsonl"):
            try:
                st = f.lstat()
            except OSError:
                continue
            if st.st_mtime >= cutoff:
                continue
            freed += st.st_size
            if dry_run:
                continue
            if offload_ok:
                try:
                    rel = f.relative_to(root)
                    tag = str(root).strip("/").replace("/", "_")
                    dst = TRANSCRIPT_OFFLOAD_ROOT / tag / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(f), str(dst))
                except OSError:
                    freed -= st.st_size
            else:
                try:
                    f.unlink()
                except OSError:
                    freed -= st.st_size
    verb = "would reclaim" if dry_run else ("moved" if offload_ok else "reclaimed")
    dest_note = f" to {TRANSCRIPT_OFFLOAD_ROOT}" if (offload_ok and not dry_run) else ""
    print(f"transcripts: {verb} {freed >> 20}MB (older than {TRANSCRIPT_DAYS:g}d)"
          f"{dest_note}")
    return freed


def reap_frames(dry_run: bool) -> int:
    """Drop browser-run frames past FRAME_DAYS. The mp4 and the manifest are
    the durable record; frames only feed the scrubbable card, and a card that
    old is history, not a live debugging surface."""
    freed = 0
    if not WORKSPACES.is_dir():
        return 0
    cutoff = time.time() - FRAME_DAYS * 86400
    for f in WORKSPACES.glob("*/attachments/bw_*.jpg"):
        try:
            st = f.lstat()
        except OSError:
            continue
        if st.st_mtime >= cutoff:
            continue
        freed += st.st_size
        if not dry_run:
            try:
                f.unlink()
            except OSError:
                freed -= st.st_size
    print(f"frames: {'would reclaim' if dry_run else 'reclaimed'} "
          f"{freed >> 20}MB (bw_*.jpg older than {FRAME_DAYS:g}d)")
    return freed


def _upload_ledgers() -> list[Path]:
    seen: set[Path] = set()
    out: list[Path] = []
    for root in (WORKSPACES, OFFLOAD_ROOT):
        if root is None or not root.is_dir():
            continue
        for led in root.glob(f"*/attachments/{UPLOAD_LEDGER}"):
            try:
                real = led.resolve()
            except OSError:
                continue
            if real not in seen:
                seen.add(real)
                out.append(real)
    return out


def _read_ledger(led: Path) -> list[dict]:
    rows = []
    try:
        lines = led.read_text().splitlines()
    except OSError:
        return rows
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict) and r.get("file"):
            rows.append(r)
    return rows


def reap_large_uploads(dry_run: bool, now: float | None = None) -> int:
    """Rotate large user uploads named in each workspace's ledger: delete past
    UPLOAD_DAYS, then oldest-first while the total exceeds UPLOAD_MAX_GB. The
    ledger is rewritten to the survivors so it never grows unbounded."""
    now = time.time() if now is None else now
    cutoff = now - UPLOAD_DAYS * 86400
    live: list[tuple[float, int, Path, Path]] = []   # (saved_at, size, file, ledger)
    for led in _upload_ledgers():
        for r in _read_ledger(led):
            name = os.path.basename(str(r["file"]))
            f = led.parent / name
            try:
                st = f.lstat()
            except OSError:
                continue
            if not os.path.isfile(f) or os.path.islink(f):
                continue
            saved_at = float(r.get("saved_at") or st.st_mtime)
            live.append((saved_at, st.st_size, f, led))
    live.sort(key=lambda e: e[0])
    total = sum(e[1] for e in live)
    cap = int(UPLOAD_MAX_GB * (1 << 30))
    doomed = []
    for e in live:
        if e[0] < cutoff or total > cap:
            doomed.append(e)
            total -= e[1]
    freed = 0
    gone: set[Path] = set()
    for _, size, f, _led in doomed:
        if dry_run:
            freed += size
            continue
        try:
            f.unlink()
            freed += size
            gone.add(f)
        except OSError:
            pass
    if not dry_run and gone:
        for led in {e[3] for e in live}:
            keep = [r for r in _read_ledger(led)
                    if (led.parent / os.path.basename(str(r["file"]))) not in gone]
            try:
                with _open_plain(led, os.O_TRUNC) as fh:
                    fh.write("".join(json.dumps(r) + "\n" for r in keep))
            except OSError:
                pass
    print(f"uploads: {'would rotate' if dry_run else 'rotated'} {len(doomed)} "
          f"file(s), {freed >> 20}MB (older than {UPLOAD_DAYS:g}d or over "
          f"{UPLOAD_MAX_GB:g}GB total)")
    return freed


# Never deleted by the pressure pass, whatever their age or thread.
_KEEP_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm",
                  ".db-journal", "-wal", "-shm", "-journal", ".log", ".jsonl")


def _is_protected_attachment(f: Path) -> bool:
    """Recordings, databases, logs, dotfiles (ledgers) and in-flight .part
    files are never pressure-reaped."""
    name = f.name.lower()
    if name.startswith(".") or name.endswith(".part"):
        return True
    if name.endswith(_KEEP_SUFFIXES) or ".log." in name:
        return True
    # Recordings: browser-run captures (bw_*), call audio, screen recordings,
    # anything filed under a recordings/ dir. Matched on the WHOLE relative
    # path so a recording one level down is still kept.
    if name.startswith("bw_"):
        return True
    return any("record" in part.lower() for part in f.parts[-4:])


def _thread_states(now: float) -> dict[str, int] | None:
    """workspace dir name -> tier (0 archived/deleted, 1 idle >= floor days).
    Threads active more recently are absent. None when the DB can't be read:
    the caller then reaps NOTHING (no proof a thread is cold = keep)."""
    import sqlite3
    if not STATE_DB.is_file():
        return None
    try:
        con = sqlite3.connect(f"file:{STATE_DB}?mode=ro", uri=True, timeout=5)
        try:
            rows = con.execute(
                "SELECT thread_ts, archived_at, deleted_at, last_active_at "
                "FROM tasks WHERE thread_ts IS NOT NULL AND thread_ts != ''"
            ).fetchall()
        finally:
            con.close()
    except Exception as e:  # noqa: BLE001
        print(f"attachments: state db unreadable ({e!r}); reaping nothing")
        return None
    idle_cut = now - PRESSURE_MIN_DAYS * 86400
    hot: set[str] = set()
    out: dict[str, int] = {}
    for ts, arch, dele, last in rows:
        name = "thread-" + str(ts).replace(".", "_")
        if (arch or 0) > 0 or (dele or 0) > 0:
            out[name] = max(out.get(name, 0), 0)
        elif last and float(last) < idle_cut:
            out[name] = max(out.get(name, 1), 1)
        else:
            hot.add(name)
    # A workspace shared with ANY recently active row is never cold.
    for name in hot:
        out.pop(name, None)
    return out


def _walk_files(root: Path, depth: int = 4):
    try:
        it = os.scandir(root)
    except OSError:
        return
    with it:
        for e in it:
            try:
                if e.is_symlink():
                    continue
                if e.is_dir(follow_symlinks=False):
                    if depth > 0 and not e.name.startswith("."):
                        yield from _walk_files(Path(e.path), depth - 1)
                elif e.is_file(follow_symlinks=False):
                    yield Path(e.path), e.stat(follow_symlinks=False)
            except OSError:
                continue


def _arrived_at(st) -> float:
    """When a file landed here. ctime can't be backdated by an unzip or
    cp -p: a file that only ARRIVED recently is recent, whatever its mtime
    claims."""
    return max(st.st_mtime, st.st_ctime)


def _pressure_target(usage) -> tuple[int, int]:
    """(trigger, goal) in free bytes for a volume."""
    trigger = max(int(PRESSURE_FREE_GB * (1 << 30)),
                  int(usage.total * PRESSURE_FREE_PCT / 100.0))
    return trigger, trigger + int(PRESSURE_HEADROOM_GB * (1 << 30))


def reap_attachments_under_pressure(dry_run: bool, now: float | None = None,
                                    usage=None, assume_pressure: bool = False
                                    ) -> int:
    """Free space on the workspaces volume by deleting the oldest large
    attachments of cold threads -- ONLY while free space is under the trigger
    (``assume_pressure`` plans as if it were, for a dry-run report).
    Archived/deleted threads go first, then idle ones; oldest first within
    each. Returns bytes freed (or that would be)."""
    now = time.time() if now is None else now
    if usage is None:
        try:
            usage = shutil.disk_usage(str(WORKSPACES))
        except OSError:
            print("attachments: workspaces volume unreadable; skipping")
            return 0
    trigger, goal = _pressure_target(usage)
    if usage.free >= trigger and not assume_pressure:
        print(f"attachments: {usage.free >> 30}GB free >= trigger "
              f"{trigger >> 30}GB; nothing to rotate")
        return 0
    need = max(0, goal - usage.free)
    if assume_pressure and need == 0:
        need = 1 << 62  # plan everything eligible
    states = _thread_states(now)
    if states is None:
        return 0
    try:
        vol_dev = os.stat(WORKSPACES).st_dev
    except OSError:
        return 0
    age_cut = now - PRESSURE_MIN_DAYS * 86400
    min_bytes = int(PRESSURE_MIN_MB * (1 << 20))
    cands: list[tuple[int, float, int, Path]] = []
    for name, tier in states.items():
        att = WORKSPACES / name / "attachments"
        try:
            if att.is_symlink() or (WORKSPACES / name).is_symlink():
                continue  # offloaded: lives on another volume, frees nothing here
        except OSError:
            continue
        if not att.is_dir():
            continue
        for f, st in _walk_files(att):
            if st.st_dev != vol_dev or st.st_size < min_bytes:
                continue
            newest = _arrived_at(st)
            if newest >= age_cut:
                continue
            if _is_protected_attachment(f.relative_to(WORKSPACES)):
                continue
            cands.append((tier, newest, st.st_size, f))
    cands.sort(key=lambda c: (c[0], c[1]))
    freed = 0
    removed = []
    for tier, newest, size, f in cands:
        if freed >= need:
            break
        if not dry_run:
            try:
                f.unlink()
            except OSError as e:
                print(f"attachments: could not remove {f}: {e}")
                continue
        freed += size
        rec = {"at": int(now), "file": str(f), "bytes": size,
               "tier": "archived" if tier == 0 else "idle",
               "age_days": round((now - newest) / 86400, 1),
               "dry_run": bool(dry_run)}
        removed.append(rec)
        print(f"attachments: {'would remove' if dry_run else 'removed'} "
              f"{f} ({size >> 20}MB, {rec['tier']}, {rec['age_days']}d)")
    if removed and not dry_run:
        try:
            PRESSURE_LOG.parent.mkdir(parents=True, exist_ok=True)
            with _open_plain(PRESSURE_LOG, os.O_APPEND | os.O_CREAT) as fh:
                for r in removed:
                    fh.write(json.dumps(r) + "\n")
        except OSError as e:
            print(f"attachments: removal log unwritable ({e})")
    print(f"attachments: {'would remove' if dry_run else 'removed'} "
          f"{len(removed)} file(s), {freed >> 20}MB of {len(cands)} eligible "
          f"(free {usage.free >> 30}GB, trigger {trigger >> 30}GB)")
    return freed


def _workspace_cwds() -> set[Path]:
    """Workspaces that some live process is sitting in. Reading /proc directly
    rather than shelling to ps, for the reason _live_worker_ages does: the
    subprocess returns None under the async app. Unreadable procfs yields an
    empty set, and the caller treats *that* as "cannot prove idle" below."""
    live: set[Path] = set()
    try:
        pids = [d for d in os.listdir("/proc") if d.isdigit()]
    except OSError:
        return live
    for pid in pids:
        try:
            cwd = Path(os.readlink(f"/proc/{pid}/cwd"))
        except OSError:
            continue
        for parent in (cwd, *cwd.parents):
            if parent.parent == WORKSPACES:
                live.add(parent)
                break
    return live


def _entry_count(p: Path) -> int:
    return sum(1 for _ in p.rglob("*"))


def _offload_dest_ok() -> bool:
    """The destination must be a real mount distinct from root, or we would be
    shuffling bytes around the same full disk and calling it progress."""
    if OFFLOAD_ROOT is None:
        return False
    try:
        if not OFFLOAD_ROOT.parent.exists():
            print(f"offload: {OFFLOAD_ROOT.parent} absent, skipping")
            return False
        if os.stat(OFFLOAD_ROOT.parent).st_dev == os.stat("/").st_dev:
            print("offload: destination is on the root device, skipping")
            return False
    except OSError as exc:
        print(f"offload: cannot stat destination ({exc}), skipping")
        return False
    return True


def offload_workspaces(dry_run: bool, live: set[Path] | None = None) -> int:
    """Relocate big idle workspaces onto OFFLOAD_ROOT, leaving a symlink.

    Returns bytes moved OFF the root filesystem. That is deliberately reported
    apart from the reaped total: nothing here is deleted, so calling it
    "reclaimed" would overstate what happened to the data."""
    if not WORKSPACES.is_dir():
        return 0
    if not _offload_dest_ok():
        return 0

    live = _workspace_cwds() if live is None else live
    procfs_ok = bool(live) or Path("/proc/self/cwd").exists()
    if not procfs_ok:
        print("offload: /proc unreadable, cannot prove any workspace idle")
        return 0

    moved = 0
    for src in sorted(WORKSPACES.iterdir()):
        if src.is_symlink() or not src.is_dir():
            continue
        if src in live:
            continue
        if _age_hours(src) < OFFLOAD_IDLE_HOURS:
            continue
        size = sum(f.lstat().st_size for f in src.rglob("*") if f.is_file())
        if size < OFFLOAD_MIN_MB * (1 << 20):
            continue
        dst = OFFLOAD_ROOT / src.name
        if dst.exists():
            continue
        if os.geteuid() != 0 and any(f.lstat().st_uid != os.geteuid() for f in src.rglob("*")):
            print(f"offload: {src.name} holds files of another account, left in place")
            continue
        print(f"offload: {'would move' if dry_run else 'move'} {src.name} "
              f"({size >> 20}MB) -> {dst}")
        if dry_run:
            moved += size
            continue
        try:
            OFFLOAD_ROOT.mkdir(parents=True, exist_ok=True)
            n_src = _entry_count(src)
            r = subprocess.run(["rsync", "-a", f"{src}/", f"{dst}/"],
                               capture_output=True, text=True, timeout=3600, **_as_data_owner())
            if r.returncode != 0:
                print(f"offload: rsync failed for {src.name}, left in place")
                shutil.rmtree(dst, ignore_errors=True)
                continue
            # Verify the copy entry-for-entry BEFORE removing the original.
            # A short copy that we then deleted would be data loss, not a
            # cleanup, so a mismatch rolls the destination back and stops.
            if _entry_count(dst) != n_src:
                print(f"offload: verify failed for {src.name}, left in place")
                shutil.rmtree(dst, ignore_errors=True)
                continue
            shutil.rmtree(src)
            src.symlink_to(dst)
            moved += size
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"offload: {src.name} failed ({exc}), left in place")
    print(f"offload: {'would move' if dry_run else 'moved'} {moved >> 20}MB "
          f"off the root filesystem (relocated, not deleted)")
    return moved


def vacuum_journal(dry_run: bool) -> None:
    if os.geteuid() != 0:
        print("journal: not root, skipping vacuum")
        return
    if dry_run:
        print(f"journal: would vacuum to {JOURNAL_MAX}")
        return
    r = subprocess.run(["journalctl", f"--vacuum-size={JOURNAL_MAX}"],
                       capture_output=True, text=True)
    tail = (r.stdout + r.stderr).strip().splitlines()
    print(f"journal: {tail[-1] if tail else 'vacuumed'}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true",
                    help="print the plan, delete nothing")
    ap.add_argument("--assume-pressure", action="store_true",
                    help="with --dry-run: plan the attachment pressure pass "
                         "as if the disk were low (reporting only)")
    args = ap.parse_args(argv)
    if args.assume_pressure and not args.dry_run:
        ap.error("--assume-pressure is a planning aid; use it with --dry-run")

    vacuum_journal(args.dry_run)
    live = _workspace_cwds()   # as root: it sees every account's processes
    _become_data_owner(prepare=not args.dry_run)   # a dry run opens the same files

    freed = 0
    freed += reap_worktrees(args.dry_run)
    freed += reap_tmp(args.dry_run)
    freed += reap_transcripts(args.dry_run)
    freed += reap_frames(args.dry_run)
    freed += reap_large_uploads(args.dry_run)
    freed += reap_attachments_under_pressure(
        args.dry_run, assume_pressure=args.assume_pressure)
    moved = offload_workspaces(args.dry_run, live)

    if moved:
        print(f"total {'movable' if args.dry_run else 'moved'}: "
              f"{moved >> 20}MB relocated to {OFFLOAD_ROOT}")
    usage = shutil.disk_usage("/")
    print(f"total {'reclaimable' if args.dry_run else 'reclaimed'}: "
          f"{freed >> 20}MB; / now {usage.used * 100 // usage.total}% used, "
          f"{usage.free >> 30}GB free")
    return 0


if __name__ == "__main__":
    sys.exit(main())
