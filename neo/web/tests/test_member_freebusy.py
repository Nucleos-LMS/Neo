"""Member coworker free/busy + own-calendar window.

THE GAP: /api/tasks/{n}/availability 403'd every non-primary requester, so a
member turn could confirm a meeting was not on the requester's calendar but
not whether it was on a coworker's. And there was no route for the requester's OWN calendar over an arbitrary window.

What these pin:
  * a member gets coworker free/busy through THEIR OWN connection;
  * free/busy only: subject / location / attendees never leave the route;
  * off-tenant addresses are refused (403), not silently queried;
  * a member with no M365 connection gets 409 and the primary token is never
    reached for;
  * /api/calendar returns the caller's own events over a bounded window.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("fastapi")

from neo.web.routes import api  # noqa: E402

MEMBER = "logan.example@example.com"
PRIMARY = "alex@example.com"


class FakeGraph:
    def __init__(self, owner: str):
        self.owner = owner
        self.calls: list[tuple] = []

    def list_calendar_events(self, *, start, end, time_zone=None, top=50):
        self.calls.append(("events", start, end, time_zone, top))
        return [
            {"start": {"dateTime": "2026-11-03T10:00:00.0000000"},
             "end": {"dateTime": "2026-11-03T11:00:00.0000000"},
             "subject": f"{self.owner} own meeting", "local_label": "Tue Nov 3, 10:00 AM",
             "isAllDay": False, "showAs": "busy"},
            {"start": {"dateTime": "2026-11-04T10:00:00"}, "end": {"dateTime": "2026-11-04T11:00:00"},
             "subject": "cancelled", "isCancelled": True},
        ]

    def _graph_call(self, method, path, json_body=None):
        self.calls.append(("graph", method, path, json_body))
        assert path == "/me/calendar/getSchedule"
        return {"value": [
            {"scheduleId": e, "scheduleItems": [
                {"start": {"dateTime": "2026-11-03T14:00:00.0000000"},
                 "end": {"dateTime": "2026-11-03T15:00:00.0000000"},
                 "status": "busy", "subject": "SECRET planning session",
                 "location": "Room 4", "isPrivate": False},
                {"start": {"dateTime": "2026-11-03T16:00:00"},
                 "end": {"dateTime": "2026-11-03T17:00:00"}, "status": "free"},
            ]}
            for e in json_body["schedules"]
        ]}


@pytest.fixture
def env(monkeypatch):
    state = {"scope": MEMBER, "graph": FakeGraph(MEMBER)}

    class _Store:
        def get_task(self, n):
            return {"task_number": n, "owner_email": state["scope"]}

    monkeypatch.setattr(api, "_user_from_session", lambda r: {"email": state["scope"]})
    monkeypatch.setattr(api, "_scoped_store", lambda r: _Store())
    monkeypatch.setattr(api, "_can_access", lambda t, r: True)
    monkeypatch.setattr(api, "_scope", lambda r: state["scope"])
    monkeypatch.setattr(api, "_scoped_graph_client", lambda r: state["graph"])
    # Calendar resolution is provider-neutral now: the route asks
    # _own_calendar, which wraps the requester's OWN client in the protocol
    # adapter. Same FakeGraph underneath, so these pins are unchanged.
    from neo.domain.calendar_adapters import MicrosoftGraphCalendar
    monkeypatch.setattr(api, "_own_calendar", lambda r, account=None: (
        None if state["graph"] is None
        else MicrosoftGraphCalendar(slug="ms_graph", client=state["graph"])))
    monkeypatch.setenv("ECHO_PRIMARY_USER", PRIMARY)

    # The shared primary token must never be constructed on a member path.
    from neo.domain import ms_graph  # type: ignore

    def _boom(*a, **k):
        raise AssertionError("primary GraphClient() reached on a member path")
    monkeypatch.setattr(ms_graph, "GraphClient", _boom)
    return state


def _body(resp):
    return resp.status_code, json.loads(resp.body)


def test_member_gets_coworker_free_busy_only(env):
    code, body = _body(api.api_availability(
        3528, object(), start="2026-11-02T00:00:00", end="2026-11-09T00:00:00",
        attendees="casey.example@example.com"))
    assert code == 200
    blocks = body["busy"]["casey.example@example.com"]
    assert blocks == [{"start": "2026-11-03T14:00:00", "end": "2026-11-03T15:00:00",
                       "status": "busy"}]
    raw = json.dumps(body["busy"])
    assert "SECRET" not in raw and "Room 4" not in raw
    # It went through the member's OWN client.
    assert any(c[0] == "graph" for c in env["graph"].calls)
    # Own events are theirs, cancelled dropped.
    assert [e["subject"] for e in body["events"]] == [f"{MEMBER} own meeting"]


def test_member_off_tenant_attendee_refused(env):
    code, body = _body(api.api_availability(
        3528, object(), start="2026-11-02T00:00:00", end="2026-11-09T00:00:00",
        attendees="casey.example@example.com,reese.example@example.org"))
    assert code == 403
    assert body["emails"] == ["reese.example@example.org"]
    assert env["graph"].calls == []


def test_member_without_connection_gets_409_not_primary(env):
    env["graph"] = None
    code, body = _body(api.api_availability(
        3528, object(), start="2026-11-02T00:00:00", end="2026-11-09T00:00:00",
        attendees="casey.example@example.com"))
    assert code == 409
    assert body["error"] == "calendar_not_connected"


def test_primary_unchanged_and_may_query_any_domain(env):
    env["scope"] = PRIMARY
    env["graph"] = FakeGraph(PRIMARY)
    code, body = _body(api.api_availability(
        1, object(), start="2026-11-02T00:00:00", end="2026-11-09T00:00:00",
        attendees="Casey.Example@example.com,reese.example@example.org"))
    assert code == 200
    # Keys echo what the caller sent (the SPA maps by its own spelling).
    assert set(body["busy"]) == {"Casey.Example@example.com", "reese.example@example.org"}


def test_window_and_attendee_bounds(env):
    code, _ = _body(api.api_availability(
        1, object(), start="2026-11-09T00:00:00", end="2026-11-02T00:00:00"))
    assert code == 400
    code, _ = _body(api.api_availability(
        1, object(), start="2026-11-01T00:00:00", end="2027-03-01T00:00:00"))
    assert code == 400
    many = ",".join(f"p{i}@example.com" for i in range(21))
    code, _ = _body(api.api_availability(
        1, object(), start="2026-11-02T00:00:00", end="2026-11-09T00:00:00", attendees=many))
    assert code == 400


def test_same_tenant_is_requesters_own_domain():
    assert api._same_tenant(MEMBER, "casey.example@example.com")
    assert api._same_tenant(MEMBER, "CASEY.EXAMPLE@Example.com")
    assert not api._same_tenant(MEMBER, "remy.example@example.org")
    assert not api._same_tenant(MEMBER, "evil@example.com.attacker.io")
    assert not api._same_tenant(MEMBER, "no-at-sign")
    assert not api._same_tenant(None, "casey.example@example.com")


def test_own_calendar_window_for_member(env):
    code, body = _body(api.api_calendar(
        object(), start="2026-11-02T00:00:00", end="2026-11-09T00:00:00"))
    assert code == 200
    assert body["time_zone"] == "America/Los_Angeles"
    assert body["events"][0]["local_label"] == "Tue Nov 3, 10:00 AM"
    assert body["events"][0]["subject"] == f"{MEMBER} own meeting"


def test_own_calendar_requires_connection_and_sane_input(env):
    code, _ = _body(api.api_calendar(object(), start="2026-11-02", end="2026-11-09",
                                     tz="Not/AZone"))
    assert code == 400
    code, _ = _body(api.api_calendar(object(), start="", end=""))
    assert code == 400
    env["graph"] = None
    code, _ = _body(api.api_calendar(object(), start="2026-11-02", end="2026-11-09"))
    assert code == 409
