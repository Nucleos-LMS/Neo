"""Triage migrated from Gmail/Google Calendar to Microsoft Graph.

These tests pin the post-migration behavior of the hourly triage pre-flight
gate and the calendar gap fetch:

  * `_count_unread_recent_emails` calls MS Graph (not Gmail), filters
    client-side for unread + within the 75-min window + not from Alex, and
    fail-opens to None on errors.
  * `_fetch_calendar_events_next_7_days` calls MS Graph calendarView (not
    Google Calendar) and normalizes the Graph event shape into the
    Google-shaped attendee dicts that `triage_readai._event_emails`
    already consumes.
"""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from neo.domain import triage


def _utc(minutes_ago: int) -> str:
    t = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes_ago)
    return t.isoformat().replace("+00:00", "Z")


class _FakeGraphClient:
    """Stand-in for ms_graph.GraphClient. Captures call args and returns
    whatever the test set on the class."""

    inbox_payload: list[dict] = []
    calendar_payload: list[dict] = []
    list_mail_calls: list[dict] = []
    list_calendar_calls: list[dict] = []
    raise_on_list_mail: Exception | None = None
    raise_on_list_calendar: Exception | None = None

    def __init__(self, *args, **kwargs):
        pass

    def list_mail(self, folder: str = "inbox", *, top: int = 25):
        self.__class__.list_mail_calls.append({"folder": folder, "top": top})
        if self.__class__.raise_on_list_mail:
            raise self.__class__.raise_on_list_mail
        return self.__class__.inbox_payload

    def list_calendar_events(self, *, start: str, end: str, top: int = 50,
                             time_zone: str | None = None):
        self.__class__.list_calendar_calls.append({
            "start": start, "end": end, "top": top, "time_zone": time_zone,
        })
        if self.__class__.raise_on_list_calendar:
            raise self.__class__.raise_on_list_calendar
        return self.__class__.calendar_payload


@pytest.fixture(autouse=True)
def _reset_fake():
    _FakeGraphClient.inbox_payload = []
    _FakeGraphClient.calendar_payload = []
    _FakeGraphClient.list_mail_calls = []
    _FakeGraphClient.list_calendar_calls = []
    _FakeGraphClient.raise_on_list_mail = None
    _FakeGraphClient.raise_on_list_calendar = None
    yield


@pytest.fixture
def patch_graph(monkeypatch):
    """Patch GraphClient on neo.domain.ms_graph, the module triage.py
    imports it from at call time."""
    import neo.domain.ms_graph as ms_graph_mod
    monkeypatch.setattr(ms_graph_mod, "GraphClient", _FakeGraphClient)
    yield


# ---------- _count_unread_recent_emails ----------


def test_count_unread_returns_zero_when_inbox_empty(patch_graph):
    _FakeGraphClient.inbox_payload = []
    assert triage._count_unread_recent_emails() == 0


def test_count_unread_counts_unread_within_window(patch_graph):
    _FakeGraphClient.inbox_payload = [
        {"isRead": False, "receivedDateTime": _utc(10),
         "from": {"emailAddress": {"address": "alex.chen@acme.example"}}},
        {"isRead": False, "receivedDateTime": _utc(45),
         "from": {"emailAddress": {"address": "morgan@acme.example"}}},
    ]
    assert triage._count_unread_recent_emails() == 2


def test_count_unread_excludes_read_messages(patch_graph):
    _FakeGraphClient.inbox_payload = [
        {"isRead": True, "receivedDateTime": _utc(5),
         "from": {"emailAddress": {"address": "alex.chen@acme.example"}}},
        {"isRead": False, "receivedDateTime": _utc(10),
         "from": {"emailAddress": {"address": "morgan@acme.example"}}},
    ]
    assert triage._count_unread_recent_emails() == 1


def test_count_unread_excludes_messages_older_than_75_min(patch_graph):
    _FakeGraphClient.inbox_payload = [
        {"isRead": False, "receivedDateTime": _utc(5),
         "from": {"emailAddress": {"address": "alex.chen@acme.example"}}},
        # Older than the 75-min window — must be excluded; because list_mail
        # is ordered desc, encountering this entry also terminates the scan.
        {"isRead": False, "receivedDateTime": _utc(120),
         "from": {"emailAddress": {"address": "morgan@acme.example"}}},
        {"isRead": False, "receivedDateTime": _utc(200),
         "from": {"emailAddress": {"address": "riley@acme.example"}}},
    ]
    assert triage._count_unread_recent_emails() == 1


def test_count_unread_excludes_messages_from_owner_himself(patch_graph):
    _FakeGraphClient.inbox_payload = [
        {"isRead": False, "receivedDateTime": _utc(5),
         "from": {"emailAddress": {"address": "alex@example.com"}}},
        {"isRead": False, "receivedDateTime": _utc(10),
         "from": {"emailAddress": {"address": "alex.chen@acme.example"}}},
    ]
    assert triage._count_unread_recent_emails() == 1


def test_count_unread_returns_none_on_graph_error(patch_graph):
    _FakeGraphClient.raise_on_list_mail = RuntimeError("graph 401")
    assert triage._count_unread_recent_emails() is None


def test_count_unread_calls_inbox_folder_with_reasonable_top(patch_graph):
    triage._count_unread_recent_emails()
    assert _FakeGraphClient.list_mail_calls == [{"folder": "inbox", "top": 25}]


# ---------- _fetch_calendar_events_next_7_days ----------


def test_fetch_calendar_calls_graph_with_seven_day_window(patch_graph):
    _FakeGraphClient.calendar_payload = []
    triage._fetch_calendar_events_next_7_days()
    assert len(_FakeGraphClient.list_calendar_calls) == 1
    call = _FakeGraphClient.list_calendar_calls[0]
    start = dt.datetime.fromisoformat(call["start"])
    end = dt.datetime.fromisoformat(call["end"])
    diff = (end - start).total_seconds()
    # 7 days = 604800 seconds, allow a few seconds of execution slack.
    assert 604780 < diff <= 604810


def test_fetch_calendar_normalizes_attendees_to_google_shape(patch_graph):
    _FakeGraphClient.calendar_payload = [
        {
            "id": "AAMk-1",
            "subject": "Parentco sync",
            "start": {"dateTime": "2026-06-09T17:00:00.0000000",
                      "timeZone": "Pacific Standard Time"},
            "end":   {"dateTime": "2026-06-09T17:30:00.0000000",
                      "timeZone": "Pacific Standard Time"},
            "attendees": [
                {"emailAddress": {"address": "morgan@acme.example",
                                  "name": "Morgan Lee"},
                 "type": "required", "status": {"response": "accepted"}},
                {"emailAddress": {"address": "riley@acme.example"},
                 "type": "optional"},
                # Malformed entry must be skipped, not crash.
                {"emailAddress": {}},
                "raw-string-attendee@acme.example",
            ],
        },
    ]
    out = triage._fetch_calendar_events_next_7_days()
    assert out is not None
    assert len(out) == 1
    ev = out[0]
    assert ev["attendees"][0]["email"] == "morgan@acme.example"
    assert ev["attendees"][0]["displayName"] == "Morgan Lee"
    assert ev["attendees"][1]["email"] == "riley@acme.example"
    # Malformed entries are dropped — len must be 2, not 4.
    assert len(ev["attendees"]) == 2


def test_fetch_calendar_returns_none_on_graph_error(patch_graph):
    _FakeGraphClient.raise_on_list_calendar = RuntimeError("graph 503")
    assert triage._fetch_calendar_events_next_7_days() is None


def test_normalized_events_flow_through_event_emails(patch_graph):
    """Integration: normalizer output is consumed unchanged by
    triage_readai._event_emails — the contract triage_readai expects."""
    from neo.domain.app_plugins.readai import followups as triage_readai
    _FakeGraphClient.calendar_payload = [
        {
            "attendees": [
                {"emailAddress": {"address": "morgan@acme.example"}},
                {"emailAddress": {"address": "riley@acme.example"}},
            ],
        },
    ]
    out = triage._fetch_calendar_events_next_7_days()
    assert out is not None
    emails = triage_readai._event_emails(out[0])
    assert "morgan@acme.example" in emails
    assert "riley@acme.example" in emails


# ---------- guarantee no Gmail/Google Calendar import on the hot path ----------


def test_triage_module_no_longer_imports_googleapiclient_at_top_level():
    """After the M365 migration the hot path should not require googleapiclient
    just to load triage. (It's still imported lazily by personal-identity
    paths if any survive, but the pre-flight + calendar fetch must not.)"""
    src = (Path(__file__).resolve().parents[1] / "domain" / "triage.py").read_text()
    # Top-level imports are the lines before the first 'def ' / 'class '.
    head = src.split("\ndef ")[0]
    assert "from googleapiclient" not in head, (
        "googleapiclient must not be a top-level import in triage.py after "
        "the M365 migration"
    )
    assert "from google.oauth2" not in head, (
        "google.oauth2 must not be a top-level import in triage.py after "
        "the M365 migration"
    )


# ---------- no Microsoft 365 on this server is not a failure ----------


def _calendar_logs(caplog, token_path=None):
    caplog.clear()
    with caplog.at_level("DEBUG", logger=triage.log.name):
        assert triage._fetch_calendar_events_next_7_days(token_path=token_path) is None
    return [r.levelname for r in caplog.records if "calendar lookup" in r.getMessage()]


def test_calendar_not_connected_is_quiet(patch_graph, caplog, tmp_path):
    from neo.domain import ms_graph
    _FakeGraphClient.raise_on_list_calendar = ms_graph.GraphDisabled("flag missing")
    assert _calendar_logs(caplog) == ["DEBUG"]
    # Connected server, but this person never signed in.
    _FakeGraphClient.raise_on_list_calendar = ms_graph.GraphCredentialError("token missing")
    assert _calendar_logs(caplog, tmp_path / "none.json") == ["DEBUG"]


def test_calendar_real_failures_still_warn(patch_graph, caplog, tmp_path):
    from neo.domain import ms_graph
    tok = tmp_path / "tok.json"
    tok.write_text("{")
    _FakeGraphClient.raise_on_list_calendar = ms_graph.GraphCredentialError("unreadable")
    assert _calendar_logs(caplog, tok) == ["WARNING"]
    assert _calendar_logs(caplog) == ["WARNING"]  # shared token gone, switch on
    _FakeGraphClient.raise_on_list_calendar = RuntimeError("graph 503")
    assert _calendar_logs(caplog, tok) == ["WARNING"]
