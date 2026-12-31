"""Is a recorded browser run LIVE, FINISHED or DEAD? Asked of the OS, not the run.

A finished run once looked live: its card said "Recorded" (read as "recording")
with a full scrub bar and no time on it at all.

The manifest's ``live`` flag is written by the recorder itself, so it cannot
tell the one case that matters: a recorder that was killed never writes
``live: false``. This module decides from facts the run cannot fake:

* ``live: false`` in the manifest = a clean ``finish()``: FINISHED, at
  ``ended_at`` (or the last manifest write, for manifests older than the
  field).
* ``live: true`` + the recorder's pid (``pid`` / ``pid_start`` / ``pid_ns`` in
  the manifest, written by ``BrowserRecorder``) still in /proc with the SAME
  start time (a recycled pid can't pass) = LIVE, or IDLE when it has written
  nothing for ``IDLE_AFTER_SECS`` (open, waiting — e.g. on a password).
* ``live: true`` + that process gone (or a zombie) = DIED, at the last write.
* ``live: true`` and the pid can't be checked (a manifest from before this
  field, a recorder in another pid namespace, /proc unreadable) = LIVE while
  writes are fresh, else STALE ("no update since HH:MM") — never a confident
  "died" the server could not verify.

/proc only — never ``ps`` (it returned None inside the async app; CLAUDE.md).

SCOPE: one task's attachments dir. A run id is a bare name; the manifest path
must resolve inside that dir. Anything else raises ``RunStateRefused``.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

# Same alphabet the recorder's run ids use (auto-YYYYMMDD-HHMMSS-pid, slugs).
RUN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# Fresh-write window when the recorder pid can't be verified (matches the
# card's old STALE_MS).
FRESH_SECS = 60
# Recorder alive but silent this long = "idle" (open, nothing changing).
IDLE_AFTER_SECS = 5 * 60


class RunStateRefused(ValueError):
    """The request names something outside the task's attachments dir."""


def manifest_path(attachments_dir: Path, run: str) -> Path:
    if not isinstance(run, str) or not RUN_RE.match(run) or ".." in run:
        raise RunStateRefused("bad run id")
    root = Path(attachments_dir).resolve()
    cand = (root / f"bw_{run}.json").resolve()
    try:
        inside = os.path.commonpath([str(root), str(cand)]) == str(root)
    except ValueError:
        inside = False
    if not inside or cand.parent != root:
        raise RunStateRefused("run outside the task")
    return cand


# -- /proc -------------------------------------------------------------------

def proc_start_ticks(pid: int | str = "self") -> int | None:
    """Field 22 of /proc/<pid>/stat (start time, clock ticks since boot)."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    try:
        # comm may contain spaces/parens; everything after the LAST ')' is fixed.
        rest = raw[raw.rindex(")") + 2:].split()
        return int(rest[19])
    except (ValueError, IndexError):
        return None


def pid_namespace(pid: int | str = "self") -> str | None:
    try:
        return os.readlink(f"/proc/{pid}/ns/pid")
    except OSError:
        return None


def recorder_identity() -> dict:
    """What a recorder writes into its manifest so the server can check it."""
    return {
        "pid": os.getpid(),
        "pid_start": proc_start_ticks("self"),
        "pid_ns": pid_namespace("self"),
    }


def recorder_alive(m: dict) -> bool | None:
    """True/False when the manifest's recorder can be checked, else None."""
    try:
        pid = int(m.get("pid") or 0)
    except (TypeError, ValueError):
        return None
    start = m.get("pid_start")
    if pid <= 0 or not isinstance(start, int):
        return None
    ns = m.get("pid_ns")
    mine = pid_namespace("self")
    if not ns or not mine or ns != mine:
        return None  # another pid namespace: this pid means something else here
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    except OSError:
        return None  # hidepid / permission: can't say
    try:
        rest = raw[raw.rindex(")") + 2:].split()
        state, ticks = rest[0], int(rest[19])
    except (ValueError, IndexError):
        return None
    if state in ("Z", "X"):
        return False
    return ticks == start


# -- the verdict ----------------------------------------------------------------

def _ms(v) -> int | None:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def run_state(attachments_dir: Path, run: str, *, now_ms: int | None = None) -> dict | None:
    """The run's state block, or None when it has no manifest."""
    p = manifest_path(attachments_dir, run)
    try:
        m = json.loads(p.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        m = None
    if not isinstance(m, dict):
        return {"run": run, "state": "unknown", "now": now_ms or int(time.time() * 1000)}
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    frames = m.get("frames") if isinstance(m.get("frames"), list) else []
    last_frame_at = _ms(frames[-1].get("t")) if frames and isinstance(frames[-1], dict) else None
    started = _ms(m.get("started_at"))
    updated = _ms(m.get("updated_at"))
    if updated is None:
        try:
            updated = int(p.stat().st_mtime * 1000)
        except OSError:
            updated = None
    last_at = max(x for x in (updated, last_frame_at, 0) if x is not None) or None
    age = max(0, (now - last_at) // 1000) if last_at else None
    duration = max(0, last_frame_at - started) if (last_frame_at and started) else 0
    outcome = m.get("outcome") or "done"

    alive = None
    ended_at = None
    if not m.get("live"):
        state = "finished"
        ended_at = _ms(m.get("ended_at")) or last_at
    else:
        alive = recorder_alive(m)
        if alive is True:
            state = "idle" if (age is not None and age > IDLE_AFTER_SECS) else "live"
        elif alive is False:
            state = "died"
            ended_at = last_at
        else:
            state = "live" if (age is not None and age <= FRESH_SECS) else "stale"
    return {
        "run": run,
        "state": state,
        "outcome": outcome if state == "finished" else None,
        "error": (str(m.get("error"))[:200] if m.get("error") else None),
        "recorder_alive": alive,
        "frames": len(frames),
        "started_at": started,
        "last_frame_at": last_frame_at,
        "last_activity_at": last_at,
        "age_secs": age,
        "ended_at": ended_at,
        "duration_ms": duration,
        "now": now,
    }
