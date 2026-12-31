"""One-off and repeating reminders, anchored to a real person's timezone.

The super admin: *"Can you remind me to call them tomorrow at 11am? You may
need to add a new capability for one off or repeat timers, time zone aware of
default time zone of requesting user unless overridden by specifying a time
zone."*

Neo could schedule a draft to send later (``scheduled_draft_sends``) but had
no way to schedule *itself* — no way to say "tell me this, then". The nearest
workaround was a calendar event, which only works for someone whose calendar
Neo can write and which puts a meeting on a day that has no meeting.

Two things this module refuses to get wrong.

**Timezones are not an afterthought.** A reminder is a WALL CLOCK promise:
"11am" means 11am where the person is, not 11am minus whatever offset happened
to be in force the day it was set. So a reminder stores the IANA zone it was
made in alongside the epoch, and every recurrence is recomputed in that zone.
An 11am daily reminder is still 11am the morning after a DST change, which is
exactly what a naive ``+86400`` gets wrong twice a year. The zone defaults to
the REQUESTER's own (``user_settings['timezone']``), never the server's — this
box runs UTC, which is already tomorrow for the super admin every evening after 5pm.

**A missed window does not become a burst.** If the service is down for a day,
a daily reminder must fire ONCE on return and then move to its next FUTURE
occurrence. ``advance_after`` walks forward past every stale slot rather than
stepping one period, so a week of downtime can't deliver seven pings at once.

Parsing English ("tomorrow at 11") is deliberately NOT here: Neo resolves the
wall-clock datetime itself (it knows the requester's "now" and their zone) and
hands this module an unambiguous local ISO string. That keeps the scheduling
math small enough to be correct and testable.
"""
from __future__ import annotations

import calendar
import datetime as _dt
import logging
import re
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

log = logging.getLogger("reminders")

# The server runs UTC; a person does not. Falling back to UTC would silently
# shift every reminder by 7-8 hours for the people who actually use Neo.
DEFAULT_TZ = "America/Los_Angeles"

CALENDAR_RULES = ("daily", "weekdays", "weekly", "monthly", "yearly")
_EVERY_RE = re.compile(r"^every:(\d+)([mhdw])$")
_MIN_INTERVAL_SECS = 60


class ReminderError(ValueError):
    """A reminder could not be scheduled as asked (bad zone, time, or rule)."""


# --------------------------------------------------------------------------
# timezone resolution
# --------------------------------------------------------------------------
def valid_tz(name: str | None) -> bool:
    if not name:
        return False
    try:
        ZoneInfo(str(name))
        return True
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return False


def resolve_tz(store: Any, user_email: str | None,
               override: str | None = None) -> str:
    """The zone a reminder for this person is anchored in.

    Order: an explicit override on the request > the user's own configured
    zone > DEFAULT_TZ. An override that names a zone we can't load is an
    ERROR, not a silent fallback — quietly reinterpreting "9am Tokyo" as 9am
    Pacific is worse than refusing.
    """
    if override:
        if not valid_tz(override):
            raise ReminderError(f"unknown timezone: {override!r}")
        return str(override)
    try:
        base = store._base if hasattr(store, "_base") else store
        pref = (base.get_user_settings(user_email) or {}).get("timezone")
        if valid_tz(pref):
            return str(pref)
    except Exception:  # noqa: BLE001 — settings are a preference, not a gate
        pass
    return DEFAULT_TZ


# --------------------------------------------------------------------------
# wall clock <-> epoch
# --------------------------------------------------------------------------
def to_epoch(local_iso: str, tz: str) -> int:
    """Interpret a naive local wall-clock ISO string in ``tz``.

    ``local_iso`` must NOT carry an offset: the whole point is that the zone
    is supplied separately and recorded, so recurrences can be recomputed.
    """
    text = (local_iso or "").strip().replace(" ", "T")
    if text.endswith("Z") or re.search(r"[+-]\d\d:?\d\d$", text):
        raise ReminderError(
            "pass a naive local wall-clock time plus a tz, not an offset: "
            f"{local_iso!r}")
    try:
        naive = _dt.datetime.fromisoformat(text)
    except ValueError as e:
        raise ReminderError(f"unparseable datetime {local_iso!r}: {e}") from e
    if naive.tzinfo is not None:
        raise ReminderError(f"expected a naive datetime, got {local_iso!r}")
    return int(naive.replace(tzinfo=ZoneInfo(tz)).timestamp())


def local(epoch: int, tz: str) -> _dt.datetime:
    return _dt.datetime.fromtimestamp(int(epoch), tz=ZoneInfo(tz))


def label(epoch: int, tz: str) -> str:
    """Human stamp, always carrying the zone — an unlabelled time in a system
    that spans zones is how "11am" becomes an argument."""
    return local(epoch, tz).strftime("%a %b %-d, %-I:%M %p %Z")


# --------------------------------------------------------------------------
# recurrence
# --------------------------------------------------------------------------
def normalize_rule(rule: str | None) -> str | None:
    """Validate a repeat rule. None/"" / "once" all mean a one-off."""
    if rule is None:
        return None
    text = str(rule).strip().lower()
    if text in ("", "once", "one-off", "oneoff", "none"):
        return None
    if text in CALENDAR_RULES:
        return text
    m = _EVERY_RE.match(text)
    if m and int(m.group(1)) > 0:
        secs = _every_seconds(text)
        if secs < _MIN_INTERVAL_SECS:
            raise ReminderError("repeat interval must be at least 1 minute")
        return text
    raise ReminderError(
        f"unknown repeat rule {rule!r}; use one of {', '.join(CALENDAR_RULES)} "
        "or every:<N><m|h|d|w>")


def _every_seconds(rule: str) -> int:
    m = _EVERY_RE.match(rule)
    if not m:
        raise ReminderError(f"not an interval rule: {rule!r}")
    n, unit = int(m.group(1)), m.group(2)
    return n * {"m": 60, "h": 3600, "d": 86400, "w": 604800}[unit]


def _add_months(d: _dt.date, months: int) -> _dt.date:
    """Calendar-month step that CLAMPS rather than overflowing. The 31st plus
    one month is the 28th/29th/30th, not "the 1st of the month after" — a
    month-end reminder must not walk forward through the year."""
    total = (d.year * 12 + (d.month - 1)) + months
    year, month = divmod(total, 12)
    month += 1
    return _dt.date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def next_occurrence(after: int, rule: str | None, tz: str) -> int | None:
    """The occurrence strictly after ``after``, keeping the WALL CLOCK fixed.

    Calendar rules re-localize each step, so 11am stays 11am across a DST
    change. Interval rules (``every:90m``) are elapsed time by definition and
    are added in absolute seconds, which is what "every 90 minutes" means.
    Returns None for a one-off.
    """
    if rule is None:
        return None
    if _EVERY_RE.match(rule):
        return int(after) + _every_seconds(rule)

    zone = ZoneInfo(tz)
    cur = _dt.datetime.fromtimestamp(int(after), tz=zone)
    wall = cur.replace(tzinfo=None)

    if rule == "daily":
        nxt = wall + _dt.timedelta(days=1)
    elif rule == "weekdays":
        nxt = wall + _dt.timedelta(days=1)
        while nxt.weekday() >= 5:  # Sat=5, Sun=6
            nxt += _dt.timedelta(days=1)
    elif rule == "weekly":
        nxt = wall + _dt.timedelta(days=7)
    elif rule == "monthly":
        nxt = _dt.datetime.combine(_add_months(wall.date(), 1), wall.time())
    elif rule == "yearly":
        day = wall.date()
        # Feb 29 clamps to Feb 28 in a common year rather than vanishing.
        target = min(day.day, calendar.monthrange(day.year + 1, day.month)[1])
        nxt = _dt.datetime.combine(
            _dt.date(day.year + 1, day.month, target), wall.time())
    else:  # pragma: no cover — normalize_rule already refused it
        raise ReminderError(f"unknown repeat rule: {rule!r}")

    return int(nxt.replace(tzinfo=zone).timestamp())


def advance_after(fired_at: int, rule: str | None, tz: str,
                  now: int) -> int | None:
    """Where a just-fired repeating reminder goes next.

    Skips every occurrence already in the past, so downtime produces ONE
    catch-up delivery and then a correct future slot — never a backlog burst.
    Bounded so a pathological rule can't spin.
    """
    if rule is None:
        return None
    nxt = next_occurrence(fired_at, rule, tz)
    guard = 0
    while nxt is not None and nxt <= int(now) and guard < 10000:
        nxt = next_occurrence(nxt, rule, tz)
        guard += 1
    return nxt


# --------------------------------------------------------------------------
# scheduling API (thin over storage, so callers never touch SQL)
# --------------------------------------------------------------------------
def schedule(store: Any, *, user_email: str, text: str,
             when_local: str | None = None, at_epoch: int | None = None,
             tz: str | None = None, repeat: str | None = None,
             task_number: int | None = None, created_by: str | None = None,
             now: int | None = None, audience: str = "user",
             retry_since: int | None = None) -> dict:
    """Create a reminder. Give it ``when_local`` (naive local ISO) or a raw
    ``at_epoch``; ``tz`` overrides the requester's own zone. ``audience``
    'agent' marks Neo's own check-in on its work (a build/worker poll): it
    fires as a turn in the thread but never pings the person. ``retry_since``
    marks a retry of an agent wake (see Store.create_reminder)."""
    import time as _time

    base = store._base if hasattr(store, "_base") else store
    ts = int(now if now is not None else _time.time())
    body = (text or "").strip()
    if not body:
        raise ReminderError("a reminder needs something to say")
    if not (user_email or "").strip():
        raise ReminderError("a reminder needs someone to remind")

    zone = resolve_tz(store, user_email, tz)
    rule = normalize_rule(repeat)

    if at_epoch is not None:
        fire_at = int(at_epoch)
    elif when_local:
        fire_at = to_epoch(when_local, zone)
    else:
        raise ReminderError("pass when_local or at_epoch")

    if fire_at <= ts:
        if rule is None:
            raise ReminderError(
                f"{label(fire_at, zone)} is in the past "
                f"(now is {label(ts, zone)})")
        # A repeating reminder whose anchor has passed starts at its next slot
        # rather than refusing — "every weekday at 9" set at 10am means
        # tomorrow, not an error.
        nxt = advance_after(fire_at, rule, zone, ts)
        if nxt is None:
            raise ReminderError("could not find a future occurrence")
        fire_at = nxt

    rid = base.create_reminder(
        user_email=user_email.strip().lower(), text=body, next_at=fire_at,
        tz=zone, repeat_rule=rule, task_number=task_number,
        created_by=(created_by or user_email), now=ts,
        audience=("agent" if (audience or "").strip().lower() == "agent"
                  else "user"),
        **({"retry_since": int(retry_since)} if retry_since else {}),
    )
    return {"id": rid, "text": body, "next_at": fire_at, "tz": zone,
            "repeat_rule": rule, "task_number": task_number,
            "when": label(fire_at, zone), "audience": audience or "user"}


def describe(rule: str | None, next_at: int, tz: str) -> str:
    """The schedule in plain words, derived from the rule + the anchor's wall
    clock ("Monthly on the 27th at 9:00 AM"). This is what a Scheduled tab
    prints under each row — computed HERE so every surface says the same
    thing, and so the weekday/day-of-month comes from real zone math, never
    hand-derivation."""
    at = local(next_at, tz)
    clock = at.strftime("%-I:%M %p")
    if rule is None:
        return "Once"
    if rule == "daily":
        return f"Daily at {clock}"
    if rule == "weekdays":
        return f"Weekdays at {clock}"
    if rule == "weekly":
        return f"Weekly on {at.strftime('%A')}s at {clock}"
    if rule == "monthly":
        day = at.day
        suffix = ("th" if 11 <= day % 100 <= 13
                  else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th"))
        return f"Monthly on the {day}{suffix} at {clock}"
    if rule == "yearly":
        return f"Yearly on {at.strftime('%b %-d')} at {clock}"
    m = _EVERY_RE.match(rule)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        name = {"m": "minute", "h": "hour", "d": "day", "w": "week"}[unit]
        return f"Every {name}" if n == 1 else f"Every {n} {name}s"
    return rule


def _decorate(row: dict) -> dict:
    tz = row.get("tz") or DEFAULT_TZ
    row["when"] = label(row["next_at"], tz)
    row["schedule"] = describe(row.get("repeat_rule"), row["next_at"], tz)
    return row


def upcoming(store: Any, user_email: str, *, limit: int = 50) -> list[dict]:
    """This person's live reminders — pending AND paused. A paused schedule
    still exists (that is the point of pausing); hiding it would make the
    pause toggle look like a delete."""
    base = store._base if hasattr(store, "_base") else store
    rows = base.list_reminders(user_email=user_email,
                               status=("pending", "paused"), limit=limit)
    return [_decorate(r) for r in rows]


def cancel(store: Any, reminder_id: int, *,
           user_email: str | None = None) -> bool:
    base = store._base if hasattr(store, "_base") else store
    return base.cancel_reminder(int(reminder_id), user_email=user_email)


# "Not passed": None means one-off for ``repeat``, so it can't double as the
# no-change marker the way it does for the other fields.
UNSET = object()


def update(store: Any, reminder_id: int, *, user_email: str,
           text: str | None = None, when_local: str | None = None,
           tz: str | None = None, repeat: object = UNSET,
           paused: bool | None = None, now: int | None = None) -> dict | None:
    """Edit a live reminder in place — the Scheduled tab's flick-to-edit.

    Returns the fresh row, or None when no live reminder with this id belongs
    to this person (the route turns that into a 404, so a guessed id looks
    identical to a missing one). Same wall-clock discipline as schedule():
    a new time is naive-local + zone, recomputed here, never an offset.
    """
    import time as _time

    base = store._base if hasattr(store, "_base") else store
    ts = int(now if now is not None else _time.time())

    row = base.get_reminder(int(reminder_id))
    if (not row or row.get("status") not in ("pending", "paused")
            or row.get("user_email") != (user_email or "").strip().lower()):
        return None

    zone = resolve_tz(store, user_email, tz) if tz else (row.get("tz") or DEFAULT_TZ)
    rule: str | None
    rule = normalize_rule(repeat) if repeat is not UNSET else row.get("repeat_rule")

    new_text: str | None = None
    if text is not None:
        new_text = text.strip()
        if not new_text:
            raise ReminderError("a reminder needs something to say")

    if when_local:
        fire_at = to_epoch(when_local, zone)
    elif tz:
        # Zone changed with no new time: the WALL CLOCK is the promise, so
        # re-anchor the same local time in the new zone ("9am" stays 9am).
        old = local(row["next_at"], row.get("tz") or DEFAULT_TZ)
        fire_at = int(old.replace(tzinfo=ZoneInfo(zone)).timestamp())
    else:
        fire_at = int(row["next_at"])

    resuming = paused is False and row.get("status") == "paused"
    if fire_at <= ts:
        if rule is not None:
            nxt = advance_after(fire_at, rule, zone, ts)
            if nxt is None:
                raise ReminderError("could not find a future occurrence")
            fire_at = nxt
        elif when_local or resuming:
            # A one-off pointed at the past can never fire — refuse the edit
            # (and a resume needs a fresh time first) rather than storing a
            # reminder that is already dead.
            raise ReminderError(
                f"{label(fire_at, zone)} is in the past "
                f"(now is {label(ts, zone)})")

    status: str | None = None
    if paused is True:
        status = "paused"
    elif paused is False:
        status = "pending"

    ok = base.update_reminder(
        int(reminder_id), user_email=user_email,
        text=new_text, next_at=fire_at, tz=zone,
        repeat_rule=rule, status=status,
    )
    if not ok:
        return None
    fresh = base.get_reminder(int(reminder_id))
    return _decorate(fresh) if fresh else None


# --------------------------------------------------------------------------
# firing
# --------------------------------------------------------------------------
AGENT_JOIN = "\n\n\u23f0 **Reminder:** "


def _is_agent(row: dict) -> bool:
    return str(row.get("audience") or "").strip().lower() == "agent"


def fire_due(store: Any, deliver: Callable[[dict], bool],
             *, now: int | None = None,
             due: Iterable[dict] | None = None,
             screen: Callable[[dict], int | None] | None = None,
             coalesce_secs: int = 0) -> int:
    """Deliver every reminder whose time has come. Returns how many landed.

    ``deliver`` is injected so this stays testable without a notification
    stack. A delivery that raises or returns falsy leaves the row PENDING so
    the next sweep retries it — a reminder that failed to arrive has not
    happened, and silently marking it done is the one outcome worse than
    late.

    Neo's OWN wakes (audience 'agent'): each one is a full model
    turn that re-reads the thread, so

    * ``screen(row)`` may answer a row without a turn: it returns the epoch
      to re-arm that same row at (a detach check-in whose job is alive and
      progressing — neo/core/agent_wake.py), or None to deliver as usual;
    * every agent row due for one task and person goes out as ONE delivery
      (texts joined, identical texts once), and with ``coalesce_secs`` a
      one-off check-in due within that window that the screen would NOT
      silence rides along instead of opening its own turn minutes later.
      All rows of a group retire together, or — on a failed delivery — all
      stay pending. User-audience reminders are never grouped or screened.
    """
    import time as _time

    base = store._base if hasattr(store, "_base") else store
    ts = int(now if now is not None else _time.time())
    window = max(0, int(coalesce_secs or 0)) if screen is not None else 0
    if due is not None:
        # The caller already chose what is due: all of it, nothing pulled.
        now_rows, ahead = list(due), []
    else:
        rows = base.list_due_reminders(now=ts + window)
        now_rows = [r for r in rows if int(r.get("next_at") or 0) <= ts]
        ahead = [r for r in rows if int(r.get("next_at") or 0) > ts]

    def _retire(row: dict) -> None:
        rid = row.get("id")
        tz = row.get("tz") or DEFAULT_TZ
        rule = row.get("repeat_rule")
        try:
            nxt = advance_after(int(row.get("next_at") or ts), rule, tz, ts)
            if nxt is None:
                base.complete_reminder(rid, fired_at=ts)
            else:
                base.advance_reminder(rid, next_at=nxt, fired_at=ts)
        except Exception as e:  # noqa: BLE001
            # Delivered but couldn't advance: complete it rather than risk an
            # unbounded repeat of the same ping every 90 seconds.
            log.warning("reminder %s advance failed (%s); completing", rid, e)
            try:
                base.complete_reminder(rid, fired_at=ts)
            except Exception:  # noqa: BLE001
                pass

    def _silenced(row: dict) -> int | None:
        if screen is None or not _is_agent(row):
            return None
        try:
            return screen(row)
        except Exception as e:  # noqa: BLE001 — a broken screen delivers
            log.warning("reminder %s screen crashed: %s", row.get("id"), e)
            return None

    # Units of delivery, in due order: a single row, or one task's agent group.
    units: list[list[dict]] = []
    groups: dict[tuple, list[dict]] = {}
    for row in now_rows:
        nxt = _silenced(row)
        if nxt is not None:
            try:
                base.advance_reminder(row.get("id"), next_at=int(nxt),
                                      fired_at=ts)
                continue
            except Exception as e:  # noqa: BLE001 — could not re-arm: deliver
                log.warning("reminder %s silent re-arm failed (%s); "
                            "delivering", row.get("id"), e)
        if _is_agent(row) and row.get("task_number"):
            key = (int(row["task_number"]),
                   str(row.get("user_email") or "").lower())
            if key not in groups:
                groups[key] = []
                units.append(groups[key])
            groups[key].append(row)
        else:
            units.append([row])
    for row in ahead:
        if not _is_agent(row) or row.get("repeat_rule") or not row.get("task_number"):
            continue
        key = (int(row["task_number"]), str(row.get("user_email") or "").lower())
        if key not in groups:
            continue
        # Only a check-in the screen would let through (finished / dead /
        # stalled) rides early; a start check or anything else keeps its slot.
        try:
            from neo.core import agent_wake as _aw  # noqa: WPS433
            if not _aw.is_checkin(row):
                continue
        except Exception:  # noqa: BLE001
            continue
        if _silenced(row) is None:
            groups[key].append(row)

    fired = 0
    for unit in units:
        if len(unit) == 1:
            payload = unit[0]
        else:
            texts: list[str] = []
            for r in unit:
                t = (r.get("text") or "").strip()
                if t and t not in texts:
                    texts.append(t)
            payload = dict(unit[0], text=AGENT_JOIN.join(texts),
                           coalesced_ids=[r.get("id") for r in unit])
            log.info("reminders %s: one turn for task %s (%d wakes, %d texts)",
                     payload["coalesced_ids"], unit[0].get("task_number"),
                     len(unit), len(texts))
        try:
            ok = bool(deliver(payload))
        except Exception as e:  # noqa: BLE001 — one bad row can't stop the rest
            log.warning("reminder %s delivery crashed: %s", payload.get("id"), e)
            continue
        if not ok:
            log.warning("reminder %s not delivered; leaving pending",
                        payload.get("id"))
            continue
        for r in unit:
            fired += 1
            _retire(r)
    return fired
