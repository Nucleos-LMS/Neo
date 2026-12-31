"""One temporary folder per background job, gone when the job ends.

The job runner (tools/detach.py) makes it, points TMPDIR, TMP, TEMP and
``NEO_JOB_SCRATCH`` at it, and drops it after the job: finished, failed, killed
or cut off by a restart. What a job wants to keep goes to ``NEO_JOB_RESULTS``
(a folder beside the job's log, never cleaned), the thread's attachments, or a
pushed commit.

A folder stays, with the reason written down, while a process, another job, a
cron line, an app or a link uses it, or while it holds code that is saved
nowhere else. The runner looks again later, less and less often.

Settings: "Delete a job's temporary folder when it ends" and "Keep a finished
job's folder for" (neo/core/storage_settings.py). Standard library only.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

from neo.core import paths, storage_settings as ss
from neo.core.storage_files import (CACHES, _git, checkout_is_saved, remove_tree)

PREFIX = "neo-job-"
MARKER = ".neo-job.json"
SCRATCH_ENV = "NEO_JOB_SCRATCH"
RESULTS_ENV = "NEO_JOB_RESULTS"
LOOK_S = 60                 # one search for users of the folder; longer = it stays
NAMED_FRESH_S = 600
MAX_PAUSE_S = 86400


def base() -> Path:
    """Short on purpose: a socket path may only be 108 characters long."""
    return Path(os.environ.get("NEO_SCRATCH_DIR") or "/tmp")


def _start_time(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[19]
    except (OSError, IndexError):
        return ""


def create(jd: Path, env: dict) -> dict:
    """``env`` plus the job's own temporary folder. Never stops a job: when the
    folder cannot be made the job runs as it did before."""
    jd = Path(jd).resolve()
    out = dict(env)
    try:
        d = Path(tempfile.mkdtemp(prefix=PREFIX, dir=base()))
        ss.write_json(d / MARKER, {"job": str(jd), "pid": os.getpid(),
                                   "start": _start_time(os.getpid()), "at": int(time.time())}, 0o600)
        results = jd / "results"
        results.mkdir(exist_ok=True)
    except OSError as e:
        print(f"no temporary folder for this job: {e.strerror}")
        return out
    out.update(TMPDIR=str(d), TMP=str(d), TEMP=str(d))
    out[SCRATCH_ENV] = str(d)
    out[RESULTS_ENV] = str(results)
    return out


def folders(mine: bool = True) -> list[Path]:
    out = []
    try:
        for e in os.scandir(base()):
            if (e.name.startswith(PREFIX) and e.is_dir(follow_symlinks=False)
                    and (e.stat(follow_symlinks=False).st_uid == os.getuid()) == mine):
                out.append(Path(e.path))
    except OSError:
        pass
    return sorted(out)


def ended(d: Path) -> float | None:
    """When the job of this folder ended, or None while it may still run."""
    m = ss.read_json(d / MARKER)
    if not m.get("job"):
        return None                       # not proven to be a job's folder
    jd = Path(m["job"])
    for name in ("exit", "DONE"):
        try:
            if ss.read_json(jd / "job.json").get("created_at", 0) <= m["at"] + 5:
                return (jd / name).stat().st_mtime
        except OSError:
            pass
    pid = int(m.get("pid") or 0)
    if pid and m.get("start") and _start_time(pid) == m["start"]:
        return None
    return float(m.get("at") or 0)        # its runner is gone: killed or restarted


# ---- may it go? -------------------------------------------------------------
def _in_process(d: Path) -> str:
    me, name = os.getpid(), d.name
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == me:
            continue
        b = f"/proc/{pid}"
        links = [f"{b}/cwd", f"{b}/exe"]
        try:
            links += [f"{b}/fd/{x}" for x in os.listdir(f"{b}/fd")]
        except OSError:
            pass
        for ln in links:
            try:
                if name in os.readlink(ln):
                    return f"process {pid} works in it"
            except OSError:
                continue
        for f in ("cmdline", "environ", "maps"):
            try:
                if name.encode() in Path(b, f).read_bytes():
                    return f"process {pid} uses it"
            except OSError:
                continue
    return ""


def _in_database(name: str) -> str:
    """An app, automation or schedule in the database names it."""
    named = ss.storage_dir() / "named.json"
    db = Path(paths.state_db_path())
    if db.exists() and os.access(db, os.R_OK):
        try:
            return "an app or schedule names it" if name in database_names(db) else ""
        except sqlite3.Error:
            return "the apps could not be checked"
    if not db.exists() and os.access(db.parent, os.X_OK):
        return ""                         # a runner without a Neo server
    got = ss.read_json(named)             # written by the service every minute
    if time.time() - (got.get("at") or 0) > NAMED_FRESH_S:
        return "the apps could not be checked"
    return "an app or schedule names it" if name in got.get("names", []) else ""


def database_names(db: Path) -> set[str]:
    import re
    pat = re.compile(re.escape(PREFIX) + r"[A-Za-z0-9_]+")
    out: set[str] = set()
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    try:
        for table, col in (("org_apps", "spec_json"), ("app_automations", "source"),
                           ("scheduled_jobs", "argv_json || ' ' || cwd"),
                           ("app_ui_files", "content"), ("app_ui_data", "value")):
            try:
                for (v,) in con.execute(f"SELECT {col} FROM {table} WHERE instr("
                                        f"CAST({col} AS BLOB), CAST(? AS BLOB))", (PREFIX,)):
                    out.update(pat.findall(v.decode("utf-8", "replace")
                                           if isinstance(v, bytes) else str(v)))
            except sqlite3.OperationalError as e:
                if "no such table" not in str(e) and "no such column" not in str(e):
                    raise
    finally:
        con.close()
    return out


def _named_elsewhere(d: Path, jd: Path) -> str:
    """A cron line, another unfinished job, an app's files or a link."""
    from neo.core.storage_use import InUse
    name = d.name
    try:
        r = subprocess.run(["crontab", "-l"], capture_output=True, text=True,
                           errors="surrogateescape", timeout=20)
        if name in r.stdout:
            return "a cron line names it"
    except FileNotFoundError:
        pass
    ws_root = Path(paths.workspace_base())
    jobs = InUse.__new__(InUse)           # only its list of unfinished jobs
    jobs.ok, jobs.text, jobs.hidden, jobs.job_text = True, "", set(), {}
    jobs.unread = []
    try:
        jobs._jobs(ws_root)
    except OSError:
        pass
    if name in jobs.text:
        return "another job that has not finished names it"
    apps = Path(paths.apps_root())
    if apps.is_dir():
        r = subprocess.run(["grep", "-rIlF", "-m1", "--exclude-dir=node_modules",
                            "--exclude-dir=.git", "--exclude=*.log", "--exclude=*.jsonl",
                            name, str(apps)], capture_output=True, text=True,
                           errors="surrogateescape", timeout=LOOK_S)
        if r.stdout.strip():
            return "an app's files name it"
    try:
        ws = ws_root / jd.relative_to(ws_root).parts[0]
    except (ValueError, IndexError):
        ws = jd.parent
    for top in (apps, ws):
        if top.is_dir():
            r = subprocess.run(["find", str(top), "-type", "d", "-name", "node_modules",
                                "-prune", "-o", "-lname", f"*{name}*", "-print", "-quit"],
                               capture_output=True, text=True, errors="surrogateescape",
                               timeout=LOOK_S)
            if r.stdout.strip():
                return "a link points into it"
    return ""


def _unsaved(d: Path) -> str:
    for root, dirs, _files in os.walk(d):
        dirs[:] = [x for x in dirs if x not in CACHES and not x.startswith("pytest-of-")
                   and not os.path.islink(os.path.join(root, x))]
        if os.path.exists(os.path.join(root, ".git")):
            if not checkout_is_saved(Path(root)):
                return "it holds code that is saved nowhere else"
            dirs[:] = [x for x in dirs if x != ".git"]
    return ""


def why_kept(d: Path, jd: Path) -> str:
    """'' when nothing uses it and nothing in it would be lost."""
    try:
        return (_in_process(d) or _in_database(d.name) or _named_elsewhere(d, jd)
                or _unsaved(d))
    except subprocess.TimeoutExpired:
        return "looking for what uses it took too long"
    except (OSError, sqlite3.Error, subprocess.SubprocessError) as e:
        return f"it could not be checked ({type(e).__name__})"


def _remove(d: Path) -> int:
    for root, dirs, files in os.walk(d):
        dirs[:] = [x for x in dirs if x not in CACHES]
        if ".git" in files:               # a linked worktree: tell its parent
            _git(root, "worktree", "remove", "--force", root)
    return remove_tree(d) if d.exists() else 0


def log_removal(kind: str, path, size: int, why: str) -> None:
    f = Path(paths.data()) / "logs" / "storage-removed.jsonl"
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        with open(f, "a") as fh:
            fh.write(json.dumps({"at": int(time.time()), "file": str(path), "bytes": size,
                                 "tier": kind, "why": why}) + "\n")
    except OSError:
        pass                              # a job account may not write there


def drop(d: Path, now: float | None = None) -> str:
    """Delete this folder if its job is over and the settings allow it.
    Returns 'gone', or why it is still there."""
    now = time.time() if now is None else now
    d = Path(d)
    if not d.name.startswith(PREFIX) or not d.is_dir() or d.is_symlink():
        return "gone" if not d.exists() else "not a job folder"
    over = ended(d)
    if over is None:
        return "its job is still running"
    p = ss.policy(fresh=True)
    if not p.on("clean_jobs"):
        return p.reason or "the rule is switched off"
    if now - over < p["job_delay_minutes"] * 60:
        return "waiting until the delay is over"
    m = ss.read_json(d / MARKER)
    if now < (m.get("again") or 0):
        return m.get("kept") or "looked at a moment ago"
    jd = Path(m["job"])
    why = why_kept(d, jd)
    if why:
        tries = int(m.get("tries") or 0) + 1
        m.update(kept=why, tries=tries, again=now + min(60 * 2 ** tries, MAX_PAUSE_S))
        ss.write_json(d / MARKER, m, 0o600)
        return why
    size = _remove(d)
    log_removal("job folders", d, size, "its job ended")
    try:
        (jd / "results").rmdir()          # only when the job put nothing in it
    except OSError:
        pass
    return "gone"


def sweep(limit_s: float = 45.0) -> int:
    """Folders of this account whose job is over: killed, restarted, delayed or
    in use when it ended. One look at a time across this account."""
    import fcntl
    todo = [d for d in folders() if ended(d) is not None]
    trash = [Path(e.path) for e in _trash()]
    if not todo and not trash:
        return 0
    if not ss.policy(fresh=True).on("clean_jobs"):
        return 0
    end, gone = time.monotonic() + limit_s, 0
    with open(base() / f".neo-job-sweep-{os.getuid()}", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0
        for t in trash:
            from neo.core.storage_files import delete_tree
            delete_tree(t)
        for d in todo:
            if time.monotonic() > end:
                break
            gone += drop(d) == "gone"
    return gone


def _trash() -> list:
    """Half-deleted folders a crash left behind."""
    try:
        return [e for e in os.scandir(base())
                if e.name.startswith(".neo-trash-") and PREFIX in e.name
                and e.stat(follow_symlinks=False).st_uid == os.getuid()
                and time.time() - e.stat(follow_symlinks=False).st_ctime > 3600]
    except OSError:
        return []
