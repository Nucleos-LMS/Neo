"""The calendar → meeting-task scan, in ONE place.

Extracted from triage.py. It lived inside the hourly email
triage job, so it inherited that job's `Mon..Fri 7..22:07 PT` timer — and
combined with the 36-hour creation window below that produced the bug Avery
reported: a Monday 8am meeting enters the 36h window at ~Saturday 8pm PT,
nothing scans over the weekend, so the task was minted at Monday 07:07 and the
prep brief landed ~50 minutes before the meeting it was for. Every week.

The fix is NOT a Sunday-evening timer (the first attempt, now reverted): a
single weekly instant still misses anything booked after it and hardcodes a
day-of-week that is wrong on holidays or a shifted week. Instead this now runs
from `neo.web.automations meetings`, the always-on poll that already fires every
15 minutes, SEVEN days a week, and already owns the meeting lifecycle. The 36h
window is then honoured continuously and a Monday-morning meeting gets its
brief on Saturday evening.

It lives here rather than staying in triage.py because triage does
`os.environ["SLACK_BOT_TOKEN"]` at import time, which would make importing it
from the automations subprocess a hard crash. Nothing in this module needs
Slack.

Idempotent and fail-open by design: dedups on the calendar event id, updates
the window when a meeting moves, cancels the task when the event cancels, and
swallows every error so a calendar hiccup can never break its caller.
"""
from __future__ import annotations

import datetime
import logging
import os
from neo.core.config import setting
import zoneinfo

log = logging.getLogger("meeting_scan")


def graph_dt_to_epoch_ms(node: dict | None) -> int | None:
    """Parse a Graph start/end node {"dateTime": "...", "timeZone": "..."} to
    epoch milliseconds.

    Graph returns naive dateTimes (no offset) interpreted in the node's
    ``timeZone`` (an IANA or Windows zone name; UTC when we don't send a
    Prefer header — which we don't, so it's typically "UTC"). We attach that
    zone so the epoch is correct regardless of the server's local time. If the
    zone is unknown/unparseable we fall back to UTC (the Graph default), which
    is the safe assumption for the un-Prefer'd calendarView response.
    """
    if not isinstance(node, dict):
        return None
    raw = node.get("dateTime")
    if not raw:
        return None
    try:
        # fromisoformat handles microseconds; strip a trailing Z if present.
        dt = datetime.datetime.fromisoformat(str(raw).replace("Z", ""))
    except ValueError:
        return None
    if dt.tzinfo is None:
        tzname = (node.get("timeZone") or "UTC").strip()
        tz = None
        try:
            tz = zoneinfo.ZoneInfo(tzname)
        except (zoneinfo.ZoneInfoNotFoundError, ValueError):
            # Narrow deliberately: a bare `except Exception` here swallowed a
            # NameError from a missing `import zoneinfo` during the
            # extraction and silently parsed every non-UTC meeting as UTC.
            # Only an unknown/invalid zone name should fall back. — Windows zone name or typo
            tz = datetime.timezone.utc
        dt = dt.replace(tzinfo=tz)
    return int(dt.timestamp() * 1000)


def meeting_prep_enabled(store, owner: str | None) -> bool:
    """The owner's "Meeting prep threads" setting (default ON).

    Fails OPEN to the default: a settings read error must not silently stop
    meeting prep for everyone, which is the behaviour before the toggle.
    """
    if not owner:
        return True
    try:
        return bool(store.get_user_settings(owner).get("meeting_prep_threads", True))
    except Exception as e:  # noqa: BLE001
        log.warning("meeting_prep_threads read failed for %s (%s)", owner, e)
        return True


def scan_and_create_meeting_tasks(store) -> dict | None:
    """Reconcile the next-7-days calendar into meeting tasks (idempotent).

    Fully wrapped fail-open: any error is logged and swallowed so a calendar
    hiccup never breaks the rest of triage.
    """
    try:
        from neo.domain.ms_graph import GraphClient  # absolute — triage runs as a script

        from neo.domain import org_people
        owner = (setting("PRIMARY_USER")
                 or org_people.primary_email()).strip().lower()
        if not owner:
            return None  # no primary user configured: nothing to scan
        # Settings -> "Meeting prep threads". OFF still runs the
        # move/cancel reconciliation below for tasks that already exist; it
        # only stops NEW meeting tasks from being minted.
        create_new = meeting_prep_enabled(store, owner)
        now = datetime.datetime.now(datetime.timezone.utc)
        now_secs = int(now.timestamp())
        start_iso = now.isoformat()
        end_iso = (now + datetime.timedelta(days=7)).isoformat()

        # RAW events — do NOT normalize (we need id/onlineMeeting/isCancelled).
        events = GraphClient().list_calendar_events(
            start=start_iso, end=end_iso, top=250,
        )

        created = updated = cancelled = 0
        for ev in events or []:
            if not isinstance(ev, dict):
                continue
            event_key = ev.get("iCalUId") or ev.get("id")
            if not event_key:
                continue

            start_ms = graph_dt_to_epoch_ms(ev.get("start"))
            end_ms = graph_dt_to_epoch_ms(ev.get("end"))

            is_cancelled = bool(ev.get("isCancelled"))
            # A cancelled event that already has a task → stop its lifecycle.
            if is_cancelled:
                existing = store.find_meeting_task(event_key)
                if existing is not None:
                    store.cancel_meeting_task(existing)
                    cancelled += 1
                continue

            # --- scope filter -------------------------------------------------
            if ev.get("isAllDay"):
                continue
            if (ev.get("showAs") or "").strip().lower() == "free":
                continue
            # Avery declined → skip.
            resp = ((ev.get("responseStatus") or {}).get("response") or "")
            if resp.strip().lower() == "declined":
                continue
            # 2+ attendees (skip solo focus blocks). Count distinct addresses.
            attendees = ev.get("attendees") or []
            attendee_count = sum(
                1 for a in attendees
                if isinstance(a, dict) and (a.get("emailAddress") or {}).get("address")
            )
            if attendee_count < 2:
                continue
            if start_ms is None or end_ms is None:
                # Can't schedule a lifecycle without a window.
                continue

            subject = (ev.get("subject") or "Meeting").strip()
            join_url = (ev.get("onlineMeeting") or {}).get("joinUrl")
            # POST step is due 90 min after the meeting ends.
            due_at = int(end_ms / 1000) + 90 * 60

            existing = store.find_meeting_task(event_key)
            if existing is not None:
                # Moved event → update the window (+recompute due). get_task to
                # see if start/end actually changed before writing.
                task = store.get_task(existing)
                if task and (
                    task.get("meeting_start_ms") != start_ms
                    or task.get("meeting_end_ms") != end_ms
                ):
                    store.update_meeting_times(
                        existing, start_ms=start_ms, end_ms=end_ms, due_at=due_at,
                    )
                    updated += 1
                continue

            # Recurring series expand into one instance per day, so a 7-day
            # creation window mints a week of identical prep tasks at once
            # (Avery: five "Daily Stand-Up" tasks flooding the
            # list). The 7-day fetch stays (move/cancel reconciliation above
            # needs it); NEW tasks are only created once the meeting is
            # within 36 hours.
            if start_ms > (now_secs + 36 * 3600) * 1000:
                continue
            if not create_new:
                continue

            # OWNERSHIP POLICY (Avery): meeting-prep
            # tasks are automation-spawned and stay owned by the automation's
            # account (the primary user, whose calendar this scan reads).
            # This is deliberate — do NOT reassign to organizer/attendees.
            # If other members' calendars are ever scanned, revisit then.
            _tn, was_created = store.create_meeting_task(
                event_id=event_key, subject=subject,
                start_ms=start_ms, end_ms=end_ms, join_url=join_url,
                owner_email=owner, now=now_secs, due_at=due_at,
            )
            if was_created:
                created += 1

        log.info(
            "meeting scan: %d created / %d updated / %d cancelled",
            created, updated, cancelled,
        )
        # RETURN the counts, don't only log them. The scan's caller is now
        # `neo.web.automations meetings`, a subprocess that configures NO
        # logging and communicates purely by print() -- so this log.info is
        # dropped by the root logger's default WARNING level and a successful
        # scan left no evidence it had run at all (found while
        # trying to verify the move: zero "meeting scan:" lines on prod).
        return {"created": created, "updated": updated, "cancelled": cancelled}
    except Exception as e:  # noqa: BLE001 — never break the caller
        log.warning("meeting-task scan failed (%s)", e, exc_info=True)
        return None

