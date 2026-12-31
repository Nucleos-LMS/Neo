"""What apps can do for the platform, asked by capability, never by vendor.

An app is a *directory* when its capability plugin (:mod:`neo.core.app_plugins`)
has a ``directory()`` hook, an *app-action executor* when it has ``executor()``, the
*analytics source* when it has ``analytics_query(database_id, sql)``. The
platform keeps the rules every app shares; the plugin keeps what only that app
knows: one hook per capability, a small typed result, no registry of its own.

    for d in app_capabilities.directories(): d.list_users(person)
    app_capabilities.executors()      # {"<slug>": <module>}
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Optional

from neo.core import app_plugins

log = logging.getLogger("neo.app_capabilities")


@dataclass(frozen=True)
class Directory:
    """An app that lists the org's people. ``source`` is the id the contacts
    settings store (so existing user settings keep matching)."""
    source: str
    list_users: Callable[[str], list]       # (the person it is for)


@dataclass(frozen=True)
class ContactSource:
    """An app that knows people, for the contact card and the address fields.
    ``source`` is stored in people's settings and used by the web UI. A lookup
    must answer for the VIEWER only: a personal account that is not theirs is
    "disconnected", never somebody else's data."""
    source: str
    label: str
    order: int                              # position on the card, lowest first
    connected: Callable[[str], bool]        # (viewer)
    lookup: Callable[..., dict]             # (email, name, viewer) -> contact_card answer
    browser_fallback: bool = False          # lookup also takes browser=
    profile_link: Optional[Callable[[str, str, str], Optional[str]]] = None  # (email, name, viewer) -> stored address
    search: Optional[Callable[[str, str], list]] = None                 # (query, viewer)


@dataclass(frozen=True)
class MeetingSource:
    """The app that records meetings. ``source`` is stored: it is the task
    source, and a meeting's thread id is ``<source>-<meeting id>``."""
    source: str
    label: str
    hosts: tuple[str, ...]           # its own web addresses, never a client's
    open_client: Callable[..., Any]  # (store=None) -> client with get_meeting(id)
    to_row: Callable[..., dict]      # (full meeting, now=) -> a cache row
    scan_followups: Callable[..., dict]
    render_followups: Callable[[dict], str]
    capture_step: str                # prompt text: how to get a call recorded

    @property
    def thread_prefix(self) -> str:
        return f"{self.source}-"


@dataclass(frozen=True)
class SkillRow:
    """A line in the skills list. ``after`` is the row it follows."""
    name: str                        # "mcp.<x>" or "wrapper.<x>"
    display: str
    category: str
    scope: str
    connections: tuple[str, ...] = ()
    after: str = ""


def _each(hook_name: str) -> list[tuple[str, Any]]:
    out: list[tuple[str, Any]] = []
    for slug in app_plugins.plugin_slugs():
        fn = app_plugins.hook(slug, hook_name)
        if fn is None:
            continue
        try:
            out.append((slug, fn()))
        except Exception:  # noqa: BLE001 — a broken plugin is "no capability"
            log.warning("app_capabilities: %s.%s failed", slug, hook_name, exc_info=True)
    return out


def directories() -> list[Directory]:
    return [d for _, d in _each("directory")]


def contact_sources() -> list[ContactSource]:
    return sorted((c for _, c in _each("contact_source")), key=lambda c: c.order)


def executors() -> dict[str, Any]:
    """Executor name (the plugin's slug) -> operations module. A record names
    one of these; it can never name a path."""
    return dict(_each("executor"))


def web_routers() -> list[Any]:
    """Routes apps bring themselves, for a sign-in a record cannot describe."""
    return [r for _, r in _each("web_router")]


_meetings: Optional[MeetingSource] = None


def meeting_source() -> Optional[MeetingSource]:
    """The app that records meetings, or None. Asked for every task row, so a
    found one is kept."""
    global _meetings
    if _meetings is None:
        _meetings = next((m for _, m in _each("meeting_source")), None)
    return _meetings


def scheduled_jobs() -> list[dict[str, Any]]:
    """Jobs apps need run on the clock (``neo.domain.scheduled_jobs``)."""
    return [dict(job) for _, jobs in _each("scheduled_jobs") for job in jobs]


def skill_rows() -> list[SkillRow]:
    return [row for _, rows in _each("skill_rows") for row in rows]


def analytics_query(database_id: int, sql: str) -> dict[str, Any]:
    """Read-only SQL through the app that answers it:
    ``{"columns": [...], "rows": [[...], ...]}``. Its own errors pass through,
    so a caller sees why a query failed."""
    for slug in app_plugins.plugin_slugs():
        fn = app_plugins.hook(slug, "analytics_query")
        if fn is not None:
            return fn(database_id, sql)
    raise RuntimeError("no analytics app is installed")
