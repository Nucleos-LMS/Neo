"""Tests for the Read.AI meeting follow-up scan (triage-readai-followups).

The hourly triage never surfaced Read.AI meetings ended since the last fire,
and never cross-checked the primary user's calendar for follow-up gaps.

neo/domain/app_plugins/readai/followups.py is the deterministic, network-free core. These tests
pin: net-new cursor advance (no re-surfacing), calendar gap detection, skipping
meetings with no action items, the draft preview citing meeting + action item,
the weekends-only noop, and the ops-contact CC heuristic. No network — the Read.AI
client is a fake mirroring meetings_since's >= filter, matching the mock pattern
in test_readai_search.py.
"""
from __future__ import annotations

import datetime
import json
import sys
import zoneinfo
from pathlib import Path


from neo.domain.app_plugins.readai import followups as triage_readai  # noqa: E402
from neo.core.storage import Store  # noqa: E402

import pytest  # noqa: E402

PT = zoneinfo.ZoneInfo("America/Los_Angeles")


@pytest.fixture(autouse=True)
def _example_org(monkeypatch):
    """The primary user is Alex Example; the ops contact is ops@example.com.
    Org data comes from settings, never code."""
    monkeypatch.setenv("ECHO_PRIMARY_USER", "alex@example.com")
    from neo.domain import org_people
    vals = {"mail_triage_ops_cc": "ops@example.com", "org_name": "Example Co"}
    monkeypatch.setattr(org_people, "setting",
                        lambda k, default="", **kw: vals.get(k, default))
    monkeypatch.setattr(org_people, "primary_email", lambda **kw: "alex@example.com")
    monkeypatch.setattr(org_people, "display_name",
                        lambda e, **kw: "Alex" if e else "")
    from neo.core import org_config
    monkeypatch.setattr(org_config, "internal_email_domains",
                        lambda **kw: {"example.com"})

# Anchor weekdays/weekends to concrete dates so the gate is unambiguous.
MONDAY = datetime.datetime(2026, 5, 25, 9, 0, tzinfo=PT)      # weekday
SATURDAY = datetime.datetime(2026, 5, 30, 9, 0, tzinfo=PT)    # weekend


class FakeReadAIClient:
    """Mirrors ReadAIClient.meetings_since: returns cached meetings with
    end_time_ms >= ts, freshest first, and records the since args it saw."""

    def __init__(self, meetings):
        self._meetings = meetings
        self.since_calls = []

    def meetings_since(self, ts):
        self.since_calls.append(ts)
        hit = [m for m in self._meetings if (m.get("end_time_ms") or 0) >= ts]
        return sorted(hit, key=lambda m: m["end_time_ms"], reverse=True)


def _meeting(mid, *, title, end_dt, action_items, participants=None,
             transcript=""):
    return {
        "id": mid,
        "title": title,
        "start_time_ms": int(end_dt.timestamp() * 1000) - 3_600_000,
        "end_time_ms": int(end_dt.timestamp() * 1000),
        "owner_email": "alex@example.com",
        "participants_json": json.dumps(participants or []),
        "summary": "",
        "action_items_json": json.dumps(action_items),
        "transcript": transcript,
        "report_url": f"https://read.ai/{mid}",
    }


# ---- (1) net-new only: second run doesn't re-surface --------------------


def test_triage_pulls_only_net_new_meetings():
    m1 = _meeting(
        "M1", title="Acme kickoff", end_dt=MONDAY - datetime.timedelta(hours=2),
        action_items=[{"text": "Alex to send the deck", "assignee": "Alex"}],
        participants=[{"name": "Pat Lee", "email": "pat@agency.example"}],
    )
    m2 = _meeting(
        "M2", title="Contoso weekly", end_dt=MONDAY - datetime.timedelta(hours=1),
        action_items=[{"text": "Alex to circulate notes", "assignee": "Alex"}],
        participants=[{"name": "Robin Marsh", "email": "robin@agency.example"}],
    )
    client = FakeReadAIClient([m1, m2])

    run1 = triage_readai.scan_readai_followups(
        client, calendar_events=[], now=MONDAY, last_cursor_ts=None,
    )
    assert run1["ran"]
    surfaced = {b["id"] for b in run1["blocks"]}
    assert surfaced == {"M1", "M2"}, "first run surfaces both net-new meetings"
    assert run1["new_cursor_ts"] == m2["end_time_ms"], "cursor = max end_time_ms"

    # Second fire uses the advanced cursor.
    run2 = triage_readai.scan_readai_followups(
        client, calendar_events=[], now=MONDAY,
        last_cursor_ts=run1["new_cursor_ts"],
    )
    assert run2["blocks"] == [], "already-surfaced meetings must not re-appear"
    # Inclusive >= means the query must start strictly AFTER the cursor.
    assert client.since_calls[-1] == m2["end_time_ms"] + 1


def test_cursor_round_trips_through_store(tmp_path):
    store = Store(tmp_path / "state.db")
    assert store.get_triage_readai_cursor() is None, "no runs yet"
    store.record_triage_run(1_700_000_000, 222_000)
    store.record_triage_run(1_700_000_100, 333_000)
    store.record_triage_run(1_700_000_200, 111_000)
    assert store.get_triage_readai_cursor() == 333_000, "cursor is MAX over runs"


# ---- (2) calendar gap detection -----------------------------------------


def test_triage_calendar_gap_detection():
    meeting = _meeting(
        "G1", title="Acme kickoff", end_dt=MONDAY - datetime.timedelta(hours=3),
        action_items=[{"text": "Alex to send the deck", "assignee": "Alex"}],
        participants=[{"name": "Pat Lee", "email": "pat@agency.example"}],
    )
    client = FakeReadAIClient([meeting])

    # No calendar follow-up booked with Pat → flagged.
    flagged = triage_readai.scan_readai_followups(
        client, calendar_events=[], now=MONDAY, last_cursor_ts=None,
    )
    block = flagged["blocks"][0]
    assert block["calendar_gap"] is True
    assert any(p["email"] == "pat@agency.example" for p in block["uncovered_participants"])
    assert ":warning:" in triage_readai.render_meeting_block(block)

    # A follow-up on the calendar with Pat clears the gap.
    covered = triage_readai.scan_readai_followups(
        client,
        calendar_events=[{"attendees": [{"email": "pat@agency.example"}]}],
        now=MONDAY, last_cursor_ts=None,
    )
    assert covered["blocks"][0]["calendar_gap"] is False


def test_calendar_gap_requires_action_item_for_owner():
    # Action item assigned to someone else → no owner action → no gap flag even
    # though the participant has nothing booked.
    meeting = _meeting(
        "G2", title="Parentco sync", end_dt=MONDAY - datetime.timedelta(hours=3),
        action_items=[{"text": "Lark to update the runbook", "assignee": "Lark"}],
        participants=[{"name": "Lark", "email": "lark@example.org"}],
    )
    client = FakeReadAIClient([meeting])
    res = triage_readai.scan_readai_followups(
        client, calendar_events=[], now=MONDAY, last_cursor_ts=None,
    )
    assert res["blocks"][0]["calendar_gap"] is False


# ---- (3) skip meetings with no action items -----------------------------


def test_triage_skips_meetings_with_no_action_items():
    has_items = _meeting(
        "A", title="Acme kickoff", end_dt=MONDAY - datetime.timedelta(hours=2),
        action_items=[{"text": "Alex to send the deck", "assignee": "Alex"}],
    )
    no_items = _meeting(
        "B", title="Parentco weekly", end_dt=MONDAY - datetime.timedelta(hours=1),
        action_items=[],
    )
    client = FakeReadAIClient([has_items, no_items])
    res = triage_readai.scan_readai_followups(
        client, calendar_events=[], now=MONDAY, last_cursor_ts=None,
    )
    assert [b["id"] for b in res["blocks"]] == ["A"]
    assert res["skipped_no_action"] == ["B"]
    # Cursor still advances past the skipped meeting so it isn't re-processed.
    assert res["new_cursor_ts"] == no_items["end_time_ms"]


# ---- (4) draft cites meeting + the specific action item -----------------


def test_triage_draft_includes_meeting_context():
    meeting = _meeting(
        "D1", title="Acme kickoff", end_dt=MONDAY - datetime.timedelta(hours=2),
        action_items=[{"text": "send the rollout deck to Pat", "assignee": "Alex"}],
        participants=[{"name": "Pat Lee", "email": "pat@agency.example"}],
    )
    client = FakeReadAIClient([meeting])
    res = triage_readai.scan_readai_followups(
        client, calendar_events=[], now=MONDAY, last_cursor_ts=None,
    )
    draft = res["blocks"][0]["draft"]
    assert "Acme kickoff" in draft["body"], "draft must cite the meeting"
    assert "send the rollout deck to Pat" in draft["body"], (
        "draft must cite the specific action item"
    )
    assert draft["to"] == "pat@agency.example"
    assert draft["auto_send"] is False, "drafts are previews, never auto-sent"
    assert "—" not in draft["body"], "no em dashes in drafted email body"


# ---- (5) weekdays-only: Saturday fire is a noop -------------------------


def test_triage_respects_weekdays_only():
    meeting = _meeting(
        "W1", title="Acme kickoff", end_dt=SATURDAY - datetime.timedelta(hours=2),
        action_items=[{"text": "Alex to send the deck", "assignee": "Alex"}],
    )
    client = FakeReadAIClient([meeting])
    res = triage_readai.scan_readai_followups(
        client, calendar_events=[], now=SATURDAY, last_cursor_ts=42,
    )
    assert res["ran"] is False
    assert res["skipped_reason"] == "weekend"
    assert res["blocks"] == []
    assert client.since_calls == [], "weekend fire must not query Read.AI"
    assert res["new_cursor_ts"] == 42, "cursor unchanged on a noop fire"


# ---- (6) CC the ops contact when scheduling/doc keywords present ---------------


def test_triage_cc_ops_contact_when_applicable():
    scheduling = _meeting(
        "C1", title="Partner sync", end_dt=MONDAY - datetime.timedelta(hours=2),
        action_items=[{"text": "Alex to schedule the next call and send the deck",
                       "assignee": "Alex"}],
        participants=[{"name": "Dana Ruiz", "email": "mailbox1150@mail.example"}],
    )
    plain = _meeting(
        "C2", title="Strategy chat", end_dt=MONDAY - datetime.timedelta(hours=1),
        action_items=[{"text": "Alex to think through the pricing tiers",
                       "assignee": "Alex"}],
        participants=[{"name": "Dana Ruiz", "email": "mailbox1150@mail.example"}],
    )
    client = FakeReadAIClient([scheduling, plain])
    res = triage_readai.scan_readai_followups(
        client, calendar_events=[], now=MONDAY, last_cursor_ts=None,
    )
    by_id = {b["id"]: b for b in res["blocks"]}
    assert by_id["C1"]["draft"]["cc"] == ["ops@example.com"], (
        "scheduling + doc keywords must CC the ops contact"
    )
    assert by_id["C2"]["draft"]["cc"] == [], (
        "a follow-up with no scheduling/doc/ops/signature keyword skips the CC"
    )


# ---- slack-user resolver path (Slack ping instead of Gmail) -------------


def test_draft_routes_to_slack_when_contact_is_known_slack_user():
    meeting = _meeting(
        "S1", title="Daily Standup", end_dt=MONDAY - datetime.timedelta(hours=2),
        action_items=[{"text": "Alex to post the recap", "assignee": "Alex"}],
        participants=[{"name": "Opal Ops", "email": "ops@example.com"}],
    )
    client = FakeReadAIClient([meeting])

    def resolver(email):
        return "U_OPS" if email == "ops@example.com" else None

    # The ops contact is internal, so they're filtered from the external recipient set;
    # the draft falls back to a Gmail draft with no external recipient.
    res = triage_readai.scan_readai_followups(
        client, calendar_events=[], now=MONDAY, last_cursor_ts=None,
        slack_user_resolver=resolver,
    )
    draft = res["blocks"][0]["draft"]
    assert draft["kind"] == "gmail"
    assert draft["to"] == ""

    # An external contact who IS a known Slack user routes to a Slack ping.
    external = _meeting(
        "S2", title="Vendor call", end_dt=MONDAY - datetime.timedelta(hours=1),
        action_items=[{"text": "Alex to confirm scope", "assignee": "Alex"}],
        participants=[{"name": "Sam Vendor", "email": "mailbox1151@mail.example"}],
    )
    res2 = triage_readai.scan_readai_followups(
        FakeReadAIClient([external]), calendar_events=[], now=MONDAY,
        last_cursor_ts=None,
        slack_user_resolver=lambda e: "U_SAM" if e == "mailbox1151@mail.example" else None,
    )
    d2 = res2["blocks"][0]["draft"]
    assert d2["kind"] == "slack" and d2["slack_user"] == "U_SAM"


# --- Sign-off is the mailbox owner's, not a hardcoded name ----

def test_the_followup_signs_with_the_mailbox_owner(monkeypatch):
    """Drafts sign with the owner of the mailbox they go out from, derived
    from the primary address, never a hardcoded name."""
    assert triage_readai.mailbox_owner_name() == "Alex"
    monkeypatch.setenv("ECHO_PRIMARY_USER", "alex.example@example.com")
    assert triage_readai.mailbox_owner_name() == "Alex Example"

    draft = triage_readai.build_draft(
        {"title": "Pilot sync", "end_time_ms": 1778097041000},
        [{"text": "send the deck", "assignee": "Alex"}],
        [{"email": "pat@external.example", "name": "Pat Doe"}],
    )
    assert draft["body"].endswith("Thanks,\n\nAlex Example")


def test_an_unconfigured_org_signs_neutrally(monkeypatch):
    """No primary user configured: no name in the sign-off, no CC, nothing
    attributed to an owner -- never another org's person."""
    monkeypatch.delenv("ECHO_PRIMARY_USER", raising=False)
    from neo.domain import org_people
    monkeypatch.setattr(org_people, "setting", lambda k, default="", **kw: default)
    monkeypatch.setattr(org_people, "primary_email", lambda **kw: "")
    assert triage_readai.mailbox_owner_name() == ""
    assert triage_readai.owner_needles() == ()
    assert triage_readai.cc_for_followup("schedule the next call") == []
    draft = triage_readai.build_draft(
        {"title": "Pilot sync", "end_time_ms": 1778097041000},
        [{"text": "send the deck", "assignee": "Alex"}],
        [{"email": "pat@external.example", "name": "Pat Doe"}],
    )
    assert draft["body"].endswith("Thanks,")
