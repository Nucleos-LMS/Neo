"""Stop Neo from paying a full model turn to learn "still running".

Measured from the session transcripts (deduped by message id, priced with
neo.core.model_prices), turns Neo opened FOR ITSELF — detach finish-wakes,
detach check-ins, agent posts, other agent reminders — were a large share of
spend, more than the turns a human opened in those same sessions. Every one
of those wakes re-reads the thread's whole context.
Check-ins are the purest waste: turns whose instructions
were "run `detach.py status`; if it is still running, `rearm` and post ONE
line". Code can answer that question for free.

So, at FIRE time (the reminders sweep, before any turn is dispatched):

* ``screen(row)`` — a detach check-in whose job is alive AND whose log moved
  since the last look is re-armed in place (same reminder id, so the job's
  finish path still cancels it) and NO turn is spawned. Only a finished,
  dead, never-started or STALLED job (nothing written since the last look)
  reaches the model, plus one periodic look after ``MAX_SILENT_SECS`` (6h)
  of silence so a job that spins forever still gets a pair of eyes.
  Everything unreadable or unexpected WAKES — the fallback is exactly the
  behaviour without the screen, never a lost check-in.
* ``coalesce_secs()`` — the sweep folds every agent wake due for one task
  (plus check-ins due within this window that screen as needing a look)
  into ONE turn, identical texts once (one busy task can have many
  check-ins pending inside one hour). See ``reminders.fire_due``.

Finish-wakes ("Detached job 'x' finished…"), start checks and every
user-audience reminder are never screened: they always become a turn.

``NEO_AGENT_WAKE_SCREEN=0`` turns the screen off; ``NEO_AGENT_WAKE_COALESCE_SECS=0``
turns the pull-forward off (rows already due together still share a turn).
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Optional

from neo.core.config import setting

log = logging.getLogger("neo.core.agent_wake")

JOBS_DIRNAME = ".echo-jobs"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# tools/detach.py::_checkin_text — keep in step (a test pins the pair).
CHECKIN_RE = re.compile(
    r"^Check-in on detached job '(?P<name>[^']+)'\. Run `python3 \S+ status "
    r"\S+ --cwd (?P<cwd>/[^`]*?)`")

DEFAULT_INTERVAL = 45 * 60
MIN_INTERVAL = 10 * 60
MAX_INTERVAL = 3 * 3600


def _int_setting(name: str, default: int) -> int:
    try:
        return int(float(setting(name, str(default))))
    except (TypeError, ValueError):
        return default


def enabled() -> bool:
    return str(setting("AGENT_WAKE_SCREEN", "1")).strip().lower() not in (
        "0", "off", "false", "no")


def coalesce_secs() -> int:
    """Pull-forward window for one task's agent wakes (default 20 min)."""
    return max(0, _int_setting("AGENT_WAKE_COALESCE_SECS", 20 * 60))


def max_silent_secs() -> int:
    return max(0, _int_setting("AGENT_CHECKIN_MAX_SILENT_SECS", 6 * 3600))


def parse_checkin(text: str) -> Optional[tuple[str, Path]]:
    """``(job name, workspace cwd)`` for a detach check-in text, else None."""
    m = CHECKIN_RE.match((text or "").strip())
    if not m:
        return None
    name, cwd = m.group("name"), m.group("cwd").strip()
    if not NAME_RE.match(name) or ".." in Path(cwd).parts:
        return None
    return name, Path(cwd)


def is_checkin(row: dict) -> bool:
    return (str(row.get("audience") or "").lower() == "agent"
            and parse_checkin(row.get("text") or "") is not None)


def _pid_alive(pid: int) -> bool:
    """Same contract as tools/detach.py::_pid_alive (EPERM = alive: the
    runner may belong to another account; a zombie is dead)."""
    try:
        if pid <= 0:
            return False
        os.kill(pid, 0)
    except (ProcessLookupError, ValueError, TypeError):
        return False
    except PermissionError:
        return True
    try:
        st = Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0]
        return st != "Z"
    except Exception:  # noqa: BLE001
        return True


def _mtime(p: Any) -> float:
    if not p:  # Path("") is the CWD — never let it pass for progress
        return 0.0
    try:
        return Path(p).stat().st_mtime
    except Exception:  # noqa: BLE001
        return 0.0


def _interval(row: dict) -> int:
    try:
        since = int(row.get("last_fired_at") or row.get("created_at") or 0)
        gap = int(row.get("next_at") or 0) - since
    except (TypeError, ValueError):
        gap = 0
    if gap <= 0:
        return DEFAULT_INTERVAL
    return max(MIN_INTERVAL, min(MAX_INTERVAL, gap))


def screen_checkin(row: dict, *, now: Optional[int] = None) -> dict:
    """``{"wake": bool, "reason": str, "next_at": int|None}``.

    ``wake`` False means: the job is alive and progressing, re-arm the SAME
    row at ``next_at`` and spawn nothing. Any doubt → wake."""
    ts = int(now if now is not None else time.time())

    def wake(reason: str) -> dict:
        return {"wake": True, "reason": reason, "next_at": None}

    if not enabled():
        return wake("screen off")
    if str(row.get("audience") or "").lower() != "agent":
        return wake("not an agent reminder")
    parsed = parse_checkin(row.get("text") or "")
    if parsed is None:
        return wake("not a detach check-in")
    name, cwd = parsed
    jd = cwd / JOBS_DIRNAME / name
    try:
        job = json.loads((jd / "job.json").read_text())
        if not isinstance(job, dict):
            return wake("job.json unreadable")
    except Exception:  # noqa: BLE001 — missing / other account's 0600 / torn
        return wake("job.json unreadable")
    if (jd / "DONE").exists() or (jd / "exit").exists():
        # The finish path books its own wake; reaching here means that wake
        # may have been lost. The model looks.
        return wake("job finished")
    try:
        pid = int((jd / "pid").read_text().strip())
    except Exception:  # noqa: BLE001
        return wake("job has not started")
    if not _pid_alive(pid):
        return wake("runner is gone")
    # A runner under ANOTHER account (an isolated turn user) cannot renew its
    # own turn token from the service secret; the model's `rearm` is what
    # refreshes it, so its finish-wake keeps working past 6h. Keep waking.
    try:
        if jd.stat().st_uid != os.geteuid():
            return wake("job runs as another account (token refresh needs rearm)")
    except Exception:  # noqa: BLE001
        return wake("job dir unreadable")
    try:
        created = int(row.get("created_at") or ts)
    except (TypeError, ValueError):
        created = ts
    cap = max_silent_secs()
    if cap and ts - created >= cap:
        return wake(f"silent for {(ts - created) // 3600}h; periodic look")
    try:
        since = int(row.get("last_fired_at") or row.get("created_at") or 0)
    except (TypeError, ValueError):
        since = 0
    moved = max(_mtime(jd / "log"), _mtime(job.get("auto_feed")))
    if moved <= since:
        return wake("stalled: no output since the last check")
    return {"wake": False, "reason": "alive and progressing",
            "next_at": ts + _interval(row)}


def screen(row: dict, *, now: Optional[int] = None) -> Optional[int]:
    """The ``reminders.fire_due`` hook: the silent re-arm time, or None to
    deliver. Never raises."""
    try:
        if not is_checkin(row):
            return None
        out = screen_checkin(row, now=now)
    except Exception:  # noqa: BLE001 — a broken screen must wake, not swallow
        log.warning("agent check-in screen failed id=%s", row.get("id"),
                    exc_info=True)
        return None
    if out["wake"]:
        log.info("agent check-in id=%s task=%s wakes: %s", row.get("id"),
                 row.get("task_number"), out["reason"])
        return None
    log.info("agent check-in id=%s task=%s re-armed silently (%s)",
             row.get("id"), row.get("task_number"), out["reason"])
    return out["next_at"]
