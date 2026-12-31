"""Settings -> "Meeting prep threads".

OFF for the owner: the calendar scan mints no NEW meeting tasks and the PREP
pass skips that owner's tasks. Default (never set) is ON and behaves exactly
as before. POST recaps are not gated by the toggle.
"""
from __future__ import annotations

import datetime
import sys
import time
import types
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.core.storage import Store  # noqa: E402
from neo.domain import meeting_scan  # noqa: E402
from neo.web import automations  # noqa: E402

OWNER = "owner@example.com"


@pytest.fixture()
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "state.db")


def _off(store: Store) -> None:
    store.set_user_settings(OWNER, {"meeting_prep_threads": False},
                            now=int(time.time()))


def _graph_node(dt: datetime.datetime) -> dict:
    return {"dateTime": dt.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"}


@pytest.fixture()
def fake_calendar(monkeypatch):
    """One in-window, two-attendee meeting 2h from now; Graph faked."""
    start = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=2)
    event = {
        "iCalUId": "evt-4357",
        "subject": "Quarterly review",
        "start": _graph_node(start),
        "end": _graph_node(start + datetime.timedelta(hours=1)),
        "attendees": [
            {"emailAddress": {"address": OWNER}},
            {"emailAddress": {"address": "guest@example.com"}},
        ],
    }

    class _Graph:
        def list_calendar_events(self, **_kw):
            return [event]

    monkeypatch.setitem(sys.modules, "neo.domain.ms_graph",
                        types.SimpleNamespace(GraphClient=_Graph))
    monkeypatch.setattr(meeting_scan, "setting",
                        lambda k, *a, **kw: OWNER if k == "PRIMARY_USER" else None)
    return event


def test_setting_defaults_on_and_round_trips(store: Store) -> None:
    assert store.get_user_settings(OWNER)["meeting_prep_threads"] is True
    _off(store)
    assert store.get_user_settings(OWNER)["meeting_prep_threads"] is False
    store.set_user_settings(OWNER, {"meeting_prep_threads": 1}, now=1)
    assert store.get_user_settings(OWNER)["meeting_prep_threads"] is True


def test_default_scan_creates_the_meeting_task(store, fake_calendar) -> None:
    counts = meeting_scan.scan_and_create_meeting_tasks(store)
    assert counts == {"created": 1, "updated": 0, "cancelled": 0}
    tn = store.find_meeting_task("evt-4357")
    assert tn is not None
    assert store.get_task(tn)["owner_email"] == OWNER


def test_off_scan_creates_nothing(store, fake_calendar) -> None:
    _off(store)
    counts = meeting_scan.scan_and_create_meeting_tasks(store)
    assert counts == {"created": 0, "updated": 0, "cancelled": 0}
    assert store.find_meeting_task("evt-4357") is None


def test_off_scan_leaves_existing_task_alone(store, fake_calendar) -> None:
    meeting_scan.scan_and_create_meeting_tasks(store)
    tn = store.find_meeting_task("evt-4357")
    before = store.get_task(tn)
    _off(store)
    meeting_scan.scan_and_create_meeting_tasks(store)
    after = store.get_task(tn)
    assert after["status"] == before["status"]
    assert after["meeting_stage"] == "prep"


def _seed_prep_task(store: Store) -> int:
    now = int(time.time())
    start_ms = (now + 3600) * 1000
    tn, _ = store.create_meeting_task(
        event_id="evt-prep", subject="Board sync",
        start_ms=start_ms, end_ms=start_ms + 3600_000, join_url=None,
        owner_email=OWNER, now=now, due_at=now + 10 * 3600,
    )
    return tn


def _record_prep(monkeypatch) -> list:
    called: list = []
    monkeypatch.setattr(
        automations, "process_meeting_prep",
        lambda _s, _r, _b, task: called.append(task["task_number"]) or True,
    )
    monkeypatch.setattr(
        automations, "process_meeting_post",
        lambda *_a, **_k: pytest.fail("POST is not due in this test"),
    )
    return called


def test_default_prep_runs(store, monkeypatch) -> None:
    tn = _seed_prep_task(store)
    called = _record_prep(monkeypatch)
    prepped, _ = automations.process_meetings(store, None, lambda **_: "")
    assert called == [tn]
    assert prepped == 1


def test_off_prep_skipped_and_stage_untouched(store, monkeypatch) -> None:
    tn = _seed_prep_task(store)
    _off(store)
    called = _record_prep(monkeypatch)
    prepped, _ = automations.process_meetings(store, None, lambda **_: "")
    assert called == []
    assert prepped == 0
    assert store.get_task(tn)["meeting_stage"] == "prep"
