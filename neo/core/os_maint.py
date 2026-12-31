"""Scheduled OS security maintenance (Settings > Updates).

Two schedules, both kept in ``$NEO_DATA/os-maint-schedule.json``:

  once   {"at": <epoch>, "restart": bool, "by": email}
         A one-time run inside the next 24 hours. ``restart`` true queues
         "maintenance" (install, then restart only if the server needs it);
         false queues "os-security" (install only). Cleared once queued.

  daily  {"enabled": bool, "time": "HH:MM", "tz": "America/Los_Angeles",
          "auto_restart": bool, "by": email}
         Every day at that local time: if a security fix is pending, install
         it (and restart if needed when auto_restart); else if auto_restart
         and a reboot is already required, restart. Nothing pending = nothing
         queued, so an up-to-date server is never restarted for no reason.

This module only DECIDES and records. Queuing goes through the same root
request path as the buttons (neo/web/routes/neo_updates.py), so a schedule
can never ask root for anything a super admin's button couldn't.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ONCE_MAX_AHEAD_SECS = 24 * 3600
# A daily slot still fires if the app was down at the exact minute, but not
# hours later in the middle of the working day.
DAILY_GRACE_SECS = 2 * 3600
DEFAULT_TZ = "America/Los_Angeles"
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class ScheduleError(ValueError):
    pass


def schedule_path() -> Path:
    if os.environ.get("NEO_OS_MAINT_SCHEDULE"):
        return Path(os.environ["NEO_OS_MAINT_SCHEDULE"])
    from neo.core import paths  # noqa: WPS433
    return paths.data() / "os-maint-schedule.json"


def load(path: Optional[Path] = None) -> dict:
    p = path or schedule_path()
    try:
        d = json.loads(p.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save(data: dict, path: Optional[Path] = None) -> None:
    p = path or schedule_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
    os.replace(tmp, p)


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ScheduleError(f"unknown time zone {name!r}") from e


def validate_once(body: Any, *, now: float, by: str) -> Optional[dict]:
    """None clears it. Otherwise {"at": epoch, "restart": bool}; the time must
    be in the future and inside the next 24 hours."""
    if body is None:
        return None
    if not isinstance(body, dict):
        raise ScheduleError("once must be an object or null")
    try:
        at = int(body.get("at"))
    except (TypeError, ValueError) as e:
        raise ScheduleError("once.at must be a unix timestamp") from e
    if at <= now:
        raise ScheduleError("once.at is in the past")
    if at > now + ONCE_MAX_AHEAD_SECS:
        raise ScheduleError("once.at must be within the next 24 hours")
    return {"at": at, "restart": bool(body.get("restart")), "by": by}


def validate_daily(body: Any, *, by: str) -> Optional[dict]:
    if body is None:
        return None
    if not isinstance(body, dict):
        raise ScheduleError("daily must be an object or null")
    t = str(body.get("time") or "")
    if not _HHMM.match(t):
        raise ScheduleError("daily.time must look like 23:00")
    tz = str(body.get("tz") or DEFAULT_TZ)
    _zone(tz)
    return {"enabled": bool(body.get("enabled", True)), "time": t, "tz": tz,
            "auto_restart": bool(body.get("auto_restart")), "by": by}


def _daily_slot(daily: dict, now: float) -> tuple[str, float]:
    """(local date key, epoch) of TODAY's slot in the schedule's zone."""
    z = _zone(daily.get("tz") or DEFAULT_TZ)
    local = datetime.fromtimestamp(now, z)
    hh, mm = (int(x) for x in daily["time"].split(":"))
    slot = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return slot.date().isoformat(), slot.timestamp()


def next_daily(daily: Optional[dict], now: float) -> Optional[int]:
    if not daily or not daily.get("enabled"):
        return None
    _, ts = _daily_slot(daily, now)
    if ts <= now:
        z = _zone(daily.get("tz") or DEFAULT_TZ)
        hh, mm = (int(x) for x in daily["time"].split(":"))
        tomorrow = (datetime.fromtimestamp(now, z) + timedelta(days=1)).replace(
            hour=hh, minute=mm, second=0, microsecond=0)
        ts = tomorrow.timestamp()
    return int(ts)


def decide(sched: dict, patch: Any, *, now: float) -> tuple[Optional[str], dict, str]:
    """What, if anything, to queue right now.

    Returns (action or None, the schedule to save, why). ``action`` is one of
    the root lane's own actions: os-security | maintenance | reboot."""
    sched = dict(sched)
    once = sched.get("once")
    if isinstance(once, dict) and once.get("at") and now >= float(once["at"]):
        sched["once"] = None
        sched["last_fired"] = {"kind": "once", "at": int(now)}
        return ("maintenance" if once.get("restart") else "os-security"), sched, "one-time run"
    daily = sched.get("daily")
    if not (isinstance(daily, dict) and daily.get("enabled") and daily.get("time")):
        return None, sched, "no schedule due"
    try:
        key, slot = _daily_slot(daily, now)
    except ScheduleError:
        return None, sched, "bad zone"
    if not (slot <= now < slot + DAILY_GRACE_SECS) or sched.get("daily_done") == key:
        return None, sched, "daily slot not due"
    sched["daily_done"] = key
    if callable(patch):  # probe only when a slot is actually due
        patch = patch() or {}
    pending = int(patch.get("security_pending") or 0)
    reboot = bool(patch.get("reboot_required"))
    restart = bool(daily.get("auto_restart"))
    if pending:
        action = "maintenance" if restart else "os-security"
    elif restart and reboot:
        action = "reboot"
    else:
        sched["last_fired"] = {"kind": "daily", "at": int(now), "action": None,
                               "why": "nothing pending"}
        return None, sched, "daily: nothing pending"
    sched["last_fired"] = {"kind": "daily", "at": int(now), "action": action}
    return action, sched, "daily slot"


def public_view(sched: dict, *, now: Optional[float] = None) -> dict:
    now = time.time() if now is None else now
    daily = sched.get("daily") if isinstance(sched.get("daily"), dict) else None
    return {"once": sched.get("once"), "daily": daily,
            "next_daily_at": next_daily(daily, now),
            "last_fired": sched.get("last_fired"),
            "last_error": sched.get("last_error")}
