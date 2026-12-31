"""The calendar interface — one capability, many provider apps.

Mirror of ``neo.domain.mail`` (read that docstring first). Added:
a member who connected Google could not have Neo read their
calendar, because /api/calendar spoke only to a Microsoft client. Avery's
ruling: no Google special-casing. Google is a connector, so the fix is a
CAPABILITY that any app may declare (``provides=("calendar:<protocol>",)``)
and a closed set of protocol adapters (``calendar_adapters``).

Named ``calendars`` (plural) on purpose: several test suites put
``neo/domain`` on ``sys.path``, and a module called ``calendar`` there would
shadow the standard library's ``calendar`` for every import after it.

WHOSE CALENDAR. Same rule as mail: ``for_user`` / ``accounts_for`` accept only
a grant the requester OWNS (``capabilities.is_own``). An org or borrowed grant
is skipped, never downgraded to. Seeing a colleague's free/busy is a separate
verb (``free_busy``) asked of the person's OWN account, never read off theirs.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("neo.calendars")

CAPABILITY = "calendar"

#: Protocols this platform can actually speak. CLOSED: each one is code.
CALENDAR_PROTOCOLS = ("microsoft_graph", "google_calendar")


class CalendarError(RuntimeError):
    """Base for interface-level calendar failures."""


class NoCalendarAccount(CalendarError):
    """Nobody has connected a calendar for this person. Carries
    ``connect_slugs`` so the caller can offer the right Connect button."""

    def __init__(self, requester: str | None, connect_slugs: list[str],
                 detail: str = ""):
        self.requester = requester
        self.connect_slugs = connect_slugs
        options = ", ".join(connect_slugs) or "a calendar provider"
        super().__init__(
            f"no calendar connected for {requester or 'this user'}"
            + (f": {detail}" if detail else "")
            + f" — connect one of: {options}")


class CalendarNotSupported(CalendarError):
    """This provider cannot do that."""


@dataclass
class Event:
    """The fields callers read, normalized across providers. ``start`` /
    ``end`` are wall-clock ISO (no offset) in the time zone that was asked
    for; ``local_label`` is code-computed ("Fri Jul 24, 10:00 AM - 11:00 AM
    PDT") and is what a model must quote, never derive."""

    id: str
    subject: str = ""
    start: str = ""
    end: str = ""
    all_day: bool = False
    local_label: str = ""
    show_as: str = ""             # busy | free | tentative | oof | ...
    location: str = ""
    organizer: str = ""
    attendees: list[str] = field(default_factory=list)
    join_url: str = ""
    web_link: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        """The JSON a route hands out (no ``raw``)."""
        return {
            "id": self.id, "start": self.start, "end": self.end,
            "subject": self.subject, "local_label": self.local_label,
            "all_day": self.all_day, "show_as": self.show_as,
            "location": self.location, "organizer": self.organizer,
            "attendees": list(self.attendees), "join_url": self.join_url,
            "web_link": self.web_link,
        }


class CalendarAccount:
    """One connected calendar. Subclassed per PROTOCOL, never per app."""

    protocol: str = ""

    def __init__(self, *, slug: str, address: str | None = None, **_: Any):
        self.slug = slug
        self.address = address or ""
        self.key = slug
        self.account: str | None = None

    def __repr__(self) -> str:  # pragma: no cover
        return f"<{type(self).__name__} {self.slug} {self.address}>"

    def list_events(self, start: str, end: str, tz: str,
                    top: int = 250) -> list[Event]:
        """The person's own events in [start, end). Cancelled events are
        dropped; recurring series are expanded into instances."""
        raise CalendarNotSupported(f"{self.protocol}: list_events")

    def free_busy(self, emails: list[str], start: str, end: str,
                  tz: str) -> dict[str, list[dict]]:
        """{email: [{start, end, status}]} — FREE/BUSY ONLY, never titles.
        ``free`` blocks are omitted."""
        raise CalendarNotSupported(f"{self.protocol}: free_busy")


# --- provider discovery ---------------------------------------------------

def _declared_providers() -> list[tuple[str, str]]:
    from neo.domain import capabilities
    return capabilities.declared(CAPABILITY, CALENDAR_PROTOCOLS)


def _protocol_of(provides: Any) -> str | None:
    from neo.domain import capabilities
    return capabilities.protocol_of(provides, CAPABILITY, CALENDAR_PROTOCOLS)


def providers() -> list[str]:
    return [slug for slug, _p in _declared_providers()]


def _adapter(protocol: str) -> type[CalendarAccount]:
    from neo.domain import calendar_adapters
    return calendar_adapters.for_protocol(protocol)


def _build(own: Any, email: str | None) -> CalendarAccount:
    acct = _adapter(own.protocol)(slug=own.slug,
                                  address=own.label or email or "",
                                  token_path=own.token_path)
    acct.key = own.key
    acct.account = own.account
    return acct


# --- resolution -----------------------------------------------------------

def accounts_for(email: str | None) -> list[CalendarAccount]:
    """EVERY calendar this person has connected, default first. OWN only."""
    from neo.domain import capabilities
    return [_build(o, email) for o in
            capabilities.own_accounts(email, CAPABILITY, _declared_providers())]


def for_user(email: str | None, account: str | None = None) -> CalendarAccount:
    """The calendar Neo may read when acting FOR ``email`` — only their own.
    ``account`` selects one of several (key, slug or address); an unknown
    selector is NoCalendarAccount, never a different calendar."""
    candidates = _declared_providers()
    if not candidates:
        raise NoCalendarAccount(email, [], "no app declares that it provides a calendar")
    from neo.domain import capabilities
    owns = capabilities.own_accounts(email, CAPABILITY, candidates)
    chosen = capabilities.select(owns, account)
    if chosen is None:
        tried = [slug for slug, _p in candidates]
        if account and owns:
            raise NoCalendarAccount(
                email, tried,
                f"no connected calendar matches {account!r} (have "
                f"{', '.join(o.key for o in owns)})")
        raise NoCalendarAccount(email, tried,
                                "none of them resolved to this person's own account")
    return _build(chosen, email)


def has_account(email: str | None) -> bool:
    try:
        for_user(email)
        return True
    except NoCalendarAccount:
        return False
