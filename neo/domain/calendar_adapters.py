"""Protocol adapters behind the calendar interface — one per KIND of server.

Closed set (each entry is real code); the APPS on top are open: any record
declaring ``provides=("calendar:google_calendar",)`` gets this adapter with
its own token. Kept out of ``calendars.py`` so the interface imports no
vendor SDK.
"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from neo.domain.calendars import (CalendarAccount, CalendarError, Event)

log = logging.getLogger("neo.calendar_adapters")


def for_protocol(protocol: str) -> type[CalendarAccount]:
    try:
        return _ADAPTERS[protocol]
    except KeyError:
        raise CalendarError(
            f"unknown calendar protocol {protocol!r}; this platform speaks "
            f"{', '.join(sorted(_ADAPTERS))}") from None


def _pin(raw: str, tz: str) -> str:
    """A naive bound means wall-clock in ``tz`` (see
    ms_graph._window_bound_iso for the bug this prevents)."""
    from neo.domain.ms_graph import _window_bound_iso
    return _window_bound_iso(raw, tz)


def _label(start: str, end: str, tz: str, all_day: bool) -> str:
    """The same code-computed label every provider's events carry."""
    from neo.domain.ms_graph import _event_local_label
    return _event_local_label({"start": {"dateTime": start, "timeZone": tz},
                               "end": {"dateTime": end, "timeZone": tz},
                               "isAllDay": all_day}, tz)


def _wall(iso: str, tz: str) -> str:
    """An aware ISO stamp → wall-clock ISO (no offset) in ``tz``."""
    from zoneinfo import ZoneInfo
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return iso[:19]
    if dt.tzinfo is not None:
        dt = dt.astimezone(ZoneInfo(tz))
    return dt.replace(tzinfo=None).isoformat()[:19]


# --- Microsoft Graph ------------------------------------------------------

class MicrosoftGraphCalendar(CalendarAccount):
    protocol = "microsoft_graph"

    def __init__(self, *, slug: str, address: str | None = None,
                 token_path: Path | None = None, client: Any = None, **_: Any):
        super().__init__(slug=slug, address=address)
        self._client = client
        self._token_path = token_path

    @property
    def client(self):
        if self._client is None:
            from neo.domain.ms_graph import GraphClient
            kw = {"token_path": self._token_path} if self._token_path else {}
            self._client = GraphClient(**kw)
        return self._client

    def list_events(self, start, end, tz, top=250):
        out = []
        for e in self.client.list_calendar_events(start=start, end=end,
                                                  time_zone=tz, top=top):
            if e.get("isCancelled"):
                continue
            out.append(Event(
                id=e.get("id") or "",
                subject=e.get("subject") or "",
                start=((e.get("start") or {}).get("dateTime") or "")[:19],
                end=((e.get("end") or {}).get("dateTime") or "")[:19],
                all_day=bool(e.get("isAllDay")),
                local_label=e.get("local_label") or "",
                show_as=e.get("showAs") or "",
                location=((e.get("location") or {}).get("displayName") or ""),
                organizer=(((e.get("organizer") or {}).get("emailAddress") or {})
                           .get("address") or ""),
                attendees=[((a.get("emailAddress") or {}).get("address") or "")
                           for a in (e.get("attendees") or [])
                           if (a.get("emailAddress") or {}).get("address")],
                join_url=((e.get("onlineMeeting") or {}).get("joinUrl") or ""),
                web_link=e.get("webLink") or "",
                raw=e,
            ))
        return out

    def free_busy(self, emails, start, end, tz):
        busy: dict[str, list[dict]] = {}
        if not emails:
            return busy
        r = self.client._graph_call("POST", "/me/calendar/getSchedule", json_body={
            "schedules": emails,
            "startTime": {"dateTime": start, "timeZone": tz},
            "endTime": {"dateTime": end, "timeZone": tz},
            "availabilityViewInterval": 30,
        })
        for s in (r or {}).get("value", []):
            who = s.get("scheduleId") or ""
            # FREE/BUSY ONLY: Graph returns subject/location on scheduleItems
            # when the target shares detail; this projection keeps them off.
            busy[who] = [
                {"start": ((it.get("start") or {}).get("dateTime") or "")[:19],
                 "end": ((it.get("end") or {}).get("dateTime") or "")[:19],
                 "status": it.get("status") or "busy"}
                for it in (s.get("scheduleItems") or [])
                if (it.get("status") or "busy") not in ("free", "workingElsewhere")
            ]
        return busy


# --- Google Calendar ------------------------------------------------------

class GoogleCalendar(CalendarAccount):
    protocol = "google_calendar"

    def __init__(self, *, slug: str, address: str | None = None,
                 token_path: Path | None = None, service: Any = None, **_: Any):
        super().__init__(slug=slug, address=address)
        self._service = service
        self._token_path = token_path

    @property
    def service(self):
        if self._service is None:
            from googleapiclient.discovery import build
            from neo.domain.mail_adapters import google_credentials
            self._service = build("calendar", "v3",
                                  credentials=google_credentials(self._token_path),
                                  cache_discovery=False)
        return self._service

    @staticmethod
    def _when(part: dict, tz: str) -> tuple[str, bool]:
        if (part or {}).get("dateTime"):
            return _wall(part["dateTime"], tz), False
        d = (part or {}).get("date") or ""
        return (f"{d}T00:00:00" if d else ""), True

    def list_events(self, start, end, tz, top=250):
        res = self.service.events().list(
            calendarId="primary", timeMin=_pin(start, tz), timeMax=_pin(end, tz),
            singleEvents=True, orderBy="startTime", timeZone=tz,
            maxResults=min(int(top), 2500)).execute()
        out = []
        for e in (res.get("items") or ()):
            if e.get("status") == "cancelled":
                continue
            s, all_day = self._when(e.get("start") or {}, tz)
            en, _ = self._when(e.get("end") or {}, tz)
            join = e.get("hangoutLink") or next(
                (ep.get("uri") for ep in
                 ((e.get("conferenceData") or {}).get("entryPoints") or ())
                 if ep.get("entryPointType") == "video"), "") or ""
            out.append(Event(
                id=e.get("id") or "",
                subject=e.get("summary") or "",
                start=s, end=en, all_day=all_day,
                local_label=_label(s, en, tz, all_day),
                show_as="free" if e.get("transparency") == "transparent" else "busy",
                location=e.get("location") or "",
                organizer=((e.get("organizer") or {}).get("email") or ""),
                attendees=[a.get("email") for a in (e.get("attendees") or ())
                           if a.get("email")],
                join_url=join,
                web_link=e.get("htmlLink") or "",
                raw=e,
            ))
        return out

    def free_busy(self, emails, start, end, tz):
        busy: dict[str, list[dict]] = {}
        if not emails:
            return busy
        r = self.service.freebusy().query(body={
            "timeMin": _pin(start, tz), "timeMax": _pin(end, tz),
            "timeZone": tz, "items": [{"id": e} for e in emails],
        }).execute()
        for who, cal in ((r or {}).get("calendars") or {}).items():
            busy[who] = [
                {"start": _wall(b.get("start") or "", tz),
                 "end": _wall(b.get("end") or "", tz), "status": "busy"}
                for b in (cal.get("busy") or ())
            ]
        return busy


_ADAPTERS: dict[str, type[CalendarAccount]] = {
    MicrosoftGraphCalendar.protocol: MicrosoftGraphCalendar,
    GoogleCalendar.protocol: GoogleCalendar,
}
