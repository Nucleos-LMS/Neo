"""Tests for the task-per-meeting calendar scan (neo/domain/triage.py).

Exercises _scan_and_create_meeting_tasks against a FRESH tmp-path Store (never
the live state.db) with fixture raw Graph event dicts. Asserts the scope
filter, dedup, cancel, and time-update logic:

  - 2+ attendee events create one meeting task each
  - 1-attendee / all-day / free / declined events are skipped
  - a cancelled event with an existing task -> cancel_meeting_task
  - a moved event (start/end changed) -> update_meeting_times
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from neo.domain import triage  # noqa: E402
from neo.core.storage import Store  # noqa: E402


# --- fixture events --------------------------------------------------------
# Graph calendarView returns naive UTC dateTimes (timeZone: "UTC") when no
# Prefer header is sent — which is exactly triage's un-Prefer'd fetch.

def _dt(iso: str) -> dict:
    return {"dateTime": iso, "timeZone": "UTC"}


def _attendee(addr: str) -> dict:
    return {"emailAddress": {"address": addr, "name": addr.split("@")[0]}}


ALEX = "alex@example.com"


def _base_event(**over) -> dict:
    ev = {
        "id": "AAA_base",
        "iCalUId": "ical-base",
        "subject": "Base meeting",
        "start": _dt("2026-07-11T17:00:00"),
        "end": _dt("2026-07-11T17:30:00"),
        "isAllDay": False,
        "isCancelled": False,
        "showAs": "busy",
        "responseStatus": {"response": "accepted"},
        "attendees": [_attendee(ALEX), _attendee("ext@acme.com")],
        "onlineMeeting": {"joinUrl": "https://teams.microsoft.com/l/meetup/xyz"},
    }
    ev.update(over)
    return ev


class _FakeGraph:
    def __init__(self, events):
        self._events = events

    def list_calendar_events(self, *, start, end, top=50, time_zone=None):
        return self._events


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "state.db")


def _run_scan(monkeypatch, store, events):
    monkeypatch.setattr(triage, "GraphClient", lambda *a, **k: _FakeGraph(events), raising=False)
    # GraphClient is imported inside the function via `from ms_graph import
    # GraphClient`; patch it there too.
    from neo.domain import ms_graph
    monkeypatch.setattr(ms_graph, "GraphClient", lambda *a, **k: _FakeGraph(events))
    triage._scan_and_create_meeting_tasks(store)


def _meeting_tasks(store) -> list[dict]:
    with store._conn() as c:
        rows = c.execute(
            "SELECT task_number FROM tasks WHERE meeting_event_id IS NOT NULL"
        ).fetchall()
    return [store.get_task(r[0]) for r in rows]


def test_two_plus_attendees_creates_one_task(monkeypatch, store):
    ev = _base_event()
    _run_scan(monkeypatch, store, [ev])
    tasks = _meeting_tasks(store)
    assert len(tasks) == 1
    t = tasks[0]
    assert t["meeting_event_id"] == "ical-base"
    assert t["meeting_stage"] == "prep"
    assert t["meeting_join_url"].startswith("https://teams")
    # due_at = end_secs + 90m. end is 17:30 UTC.
    import datetime
    end_secs = int(datetime.datetime(2026, 7, 11, 17, 30, tzinfo=datetime.timezone.utc).timestamp())
    assert t["meeting_due_at"] == end_secs + 90 * 60


def test_dedup_no_duplicate_on_rescan(monkeypatch, store):
    ev = _base_event()
    _run_scan(monkeypatch, store, [ev])
    _run_scan(monkeypatch, store, [ev])  # re-run same window
    assert len(_meeting_tasks(store)) == 1


def test_solo_allday_free_declined_skipped(monkeypatch, store):
    events = [
        _base_event(id="solo", iCalUId="ical-solo", attendees=[_attendee(ALEX)]),
        _base_event(id="allday", iCalUId="ical-allday", isAllDay=True),
        _base_event(id="free", iCalUId="ical-free", showAs="free"),
        _base_event(id="decl", iCalUId="ical-decl",
                    responseStatus={"response": "declined"}),
    ]
    _run_scan(monkeypatch, store, events)
    assert _meeting_tasks(store) == [] or len(_meeting_tasks(store)) == 0


def test_cancelled_event_cancels_existing_task(monkeypatch, store):
    ev = _base_event()
    _run_scan(monkeypatch, store, [ev])
    tn = _meeting_tasks(store)[0]["task_number"]
    # Now the same event comes back cancelled.
    _run_scan(monkeypatch, store, [_base_event(isCancelled=True)])
    t = store.get_task(tn)
    assert t["meeting_stage"] == "done"
    assert t["meeting_due_at"] is None
    assert t["status"] == "done"


def test_cancelled_with_no_existing_task_is_noop(monkeypatch, store):
    _run_scan(monkeypatch, store, [_base_event(isCancelled=True)])
    assert len(_meeting_tasks(store)) == 0


def test_moved_event_updates_times(monkeypatch, store):
    ev = _base_event()
    _run_scan(monkeypatch, store, [ev])
    tn = _meeting_tasks(store)[0]["task_number"]
    old = store.get_task(tn)
    old_start = old["meeting_start_ms"]

    moved = _base_event(
        start=_dt("2026-07-11T19:00:00"),
        end=_dt("2026-07-11T19:30:00"),
    )
    _run_scan(monkeypatch, store, [moved])
    t = store.get_task(tn)
    assert t["meeting_start_ms"] != old_start
    assert len(_meeting_tasks(store)) == 1  # still one task, just updated
    # due recomputed to new end + 90m
    import datetime
    end_secs = int(datetime.datetime(2026, 7, 11, 19, 30, tzinfo=datetime.timezone.utc).timestamp())
    assert t["meeting_due_at"] == end_secs + 90 * 60


def test_recurring_occurrences_distinct_keys(monkeypatch, store):
    # Two occurrences of a recurring series expand to distinct iCalUId/id.
    occ1 = _base_event(id="occ1", iCalUId="ical-occ1",
                       start=_dt("2026-07-11T17:00:00"), end=_dt("2026-07-11T17:30:00"))
    occ2 = _base_event(id="occ2", iCalUId="ical-occ2",
                       start=_dt("2026-07-12T17:00:00"), end=_dt("2026-07-12T17:30:00"))
    _run_scan(monkeypatch, store, [occ1, occ2])
    assert len(_meeting_tasks(store)) == 2


def test_graph_dt_timezone_parsing():
    # naive dt in a non-UTC zone converts correctly to epoch ms.
    import datetime
    ny = triage._graph_dt_to_epoch_ms(
        {"dateTime": "2026-07-11T13:00:00", "timeZone": "America/New_York"}
    )
    # 13:00 EDT == 17:00 UTC
    expect = int(datetime.datetime(2026, 7, 11, 17, 0, tzinfo=datetime.timezone.utc).timestamp() * 1000)
    assert ny == expect
    # unknown zone falls back to UTC
    utc = triage._graph_dt_to_epoch_ms({"dateTime": "2026-07-11T17:00:00", "timeZone": "Bogus/Zone"})
    assert utc == expect
    assert triage._graph_dt_to_epoch_ms(None) is None
    assert triage._graph_dt_to_epoch_ms({"timeZone": "UTC"}) is None
