"""Is the job behind a progress card ALIVE? Asked of the OS, not the job.

A progress card must say whether its job is alive: a bar that sits still can
mean the job died hours ago or is minutes from finishing.

A progress feed's ``updated`` stamp is written by whatever writes the feed —
often a SEPARATE feed process — so it stays fresh while the real job is dead,
and a bar that moves only on milestones looks frozen while the job is fine.
Neither says anything about the job. This module does, from facts the job
cannot fake:

* the detached job's runner pid (``tools/detach.py`` writes
  ``<workspace>/.echo-jobs/<name>/pid``), checked in /proc — never ``ps`` (it
  returned None inside the async app, see CLAUDE.md) — and checked to still BE
  that job's runner (``detach.py _run <jobdir>`` in its cmdline), so a recycled
  pid can't read as alive;
* ``exit`` / ``DONE`` in the same dir;
* the newest mtime among the job's log and any ``watch`` paths the feed names.

SCOPE: everything resolves inside ONE task workspace. A job name is a bare
detach name; a watch path is workspace-relative and must still be inside the
workspace after symlinks resolve. Anything else raises ``LivenessRefused`` —
a card must never become a way to stat another task's files.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

from . import safe_files

JOBS_DIRNAME = ".echo-jobs"
# Same rule as tools/detach.py NAME_RE.
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# No activity for this long while the process lives = "possibly hung".
HUNG_AFTER_SECS = 15 * 60
MAX_WATCH = 8
# The runner stamps the log right after it starts; a log no newer than this
# past started_at carries only that header.
LOG_HEADER_GRACE_SECS = 5
# A watched directory is walked for its newest mtime; cap the walk so a huge
# tree can't make a poll expensive.
MAX_WALK_ENTRIES = 5000


class LivenessRefused(ValueError):
    """The request names something outside the task's own workspace."""


def _inside(root: Path, cand: Path) -> bool:
    try:
        return os.path.commonpath([str(root), str(cand)]) == str(root)
    except ValueError:
        return False


def job_dir(workspace: Path, name: str) -> Path:
    if not isinstance(name, str) or not NAME_RE.match(name) or ".." in name:
        raise LivenessRefused("bad job name")
    root = Path(workspace).resolve()
    jd = (root / JOBS_DIRNAME / name).resolve()
    if not _inside(root, jd):
        raise LivenessRefused("job outside the workspace")
    return jd


def watch_path(workspace: Path, rel: str) -> Path:
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        raise LivenessRefused("bad watch path")
    if rel.startswith("/") or rel.startswith("\\") or ".." in rel.replace("\\", "/").split("/"):
        raise LivenessRefused("watch path must be workspace-relative")
    root = Path(workspace).resolve()
    cand = (root / rel).resolve()
    if not _inside(root, cand):
        raise LivenessRefused("watch path outside the workspace")
    return cand


def _proc_state(pid: int) -> str | None:
    """Single-letter /proc state, or None when there is no such process."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError:
        return "?"  # exists, unreadable
    try:
        return raw.rsplit(")", 1)[1].split()[0]
    except IndexError:
        return "?"


def _is_runner(pid: int, jd: Path) -> bool:
    """Does ``pid`` still belong to THIS job's detach runner? A pid file
    outlives its process and pids are recycled; an unreadable cmdline (another
    user's process under hidepid) is given the benefit of the doubt."""
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except FileNotFoundError:
        return False
    except OSError:
        return True
    args = [a.decode(errors="replace") for a in argv if a]
    return "_run" in args and bool(args) and (
        args[-1] == str(jd) or Path(args[-1]).name == jd.name)


def _newest_mtime(p: Path, budget: list) -> float:
    try:
        st = p.stat()
    except OSError:
        return 0.0
    best = st.st_mtime
    if p.is_dir():
        for dirpath, dirnames, filenames in os.walk(p):
            for n in filenames + dirnames:
                if budget[0] <= 0:
                    return best
                budget[0] -= 1
                try:
                    best = max(best, os.lstat(os.path.join(dirpath, n)).st_mtime)
                except OSError:
                    pass
    return best


def _read(p: Path) -> str | None:
    try:
        with safe_files.open_read(p) as fh:
            return fh.read().decode("utf-8", "replace").strip()
    except OSError:
        return None


def liveness(workspace, job: str | None = None, watch: list | None = None,
             *, now: float | None = None) -> dict:
    """{state, alive, pid_exists, exit, done, running_secs, last_activity_secs}.

    ``state``: running | hung | stopped | finished | unknown. Raises
    ``LivenessRefused`` for any name or path outside ``workspace``.
    """
    now = time.time() if now is None else now
    ws = Path(workspace)
    watch = [w for w in (watch or []) if w][:MAX_WATCH]
    watched = [watch_path(ws, w) for w in watch]  # refuse BEFORE any stat
    jd = job_dir(ws, job) if job else None

    out = {"job": job, "state": "unknown", "alive": False, "pid_exists": False,
           "exit": None, "done": False, "running_secs": None,
           "last_activity_secs": None, "hung_after_secs": HUNG_AFTER_SECS}
    budget = [MAX_WALK_ENTRIES]
    newest = 0.0
    for w in watched:
        newest = max(newest, _newest_mtime(w, budget))

    if jd is not None and jd.is_dir():
        pid_txt = _read(jd / "pid")
        pid = int(pid_txt) if pid_txt and pid_txt.isdigit() else None
        st = _proc_state(pid) if pid else None
        out["pid_exists"] = bool(st) and st not in ("Z", "X") and _is_runner(pid, jd)
        ex = _read(jd / "exit")
        if ex is not None:
            out["exit"] = int(ex) if re.fullmatch(r"-?\d+", ex) else ex
        out["done"] = (jd / "DONE").exists()
        log_m = _newest_mtime(jd / "log", budget)
        started = None
        try:
            import json
            meta = json.loads((jd / "job.json").read_text())
            started = meta.get("started_at")
            finished = meta.get("finished_at")
        except (OSError, ValueError):
            finished = None
        if started is None:
            try:
                started = (jd / "pid").stat().st_mtime
            except OSError:
                started = None
        # A log written only by the runner's own "=== start" line says
        # nothing about the work (the job writes elsewhere and declared no
        # "watch"): that is NO activity signal, not an hour of silence. Seen
        # on several lane jobs, all healthy, all reading "hung".
        if log_m and not (started and log_m <= float(started) + LOG_HEADER_GRACE_SECS):
            newest = max(newest, log_m)
        if started:
            end = finished if (finished and not out["pid_exists"]) else now
            out["running_secs"] = max(0, int(end - float(started)))
        out["alive"] = out["pid_exists"]
        if out["alive"]:
            out["state"] = "running"
        elif out["exit"] is not None or out["done"]:
            ok = out["exit"] in (0, None) and out["done"]
            out["state"] = "finished" if ok else "stopped"
        elif pid is not None:
            out["state"] = "stopped"  # a pid that is gone with no exit = killed
        else:
            out["state"] = "unknown"  # queued, not started yet
    if newest:
        out["last_activity_secs"] = max(0, int(now - newest))
    if (out["state"] == "running" and out["last_activity_secs"] is not None
            and out["last_activity_secs"] > HUNG_AFTER_SECS):
        out["state"] = "hung"
    return out
