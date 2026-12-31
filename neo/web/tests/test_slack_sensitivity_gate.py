"""D2/S5 — the sensitivity gate survives the move to the unified path.

Neo's Slack allowlist is open, but Neo runs on the DATA OWNER's
connections: when someone other than the owner asks, the drafted reply is
screened before it reaches the channel. That screen lived inside the bot.py
turn that D2/S3 stops running — so without this, flipping ECHO_SLACK_UNIFIED
on would have quietly removed the gate from every non-owner Slack turn. That
is the kind of regression nobody notices until it has already happened.

Pinned:
  1. Owner asking, or gate disabled → no screen at all (no classifier call).
  2. Non-owner → screened. 'block' refuses in-thread; 'hold' parks a pending
     approval AND tells the requester; 'share' delivers the REDACTED text.
  3. Whatever the verdict, the STORE keeps the full reply — the web thread
     always has — and the mirror to Slack is suppressed so the channel gets
     the gate's output exactly once.
  4. A hold uses the same pending_approvals row + magic-link card the legacy
     path used, so the existing release path posts it. Two release
     mechanisms is how a held reply gets posted twice.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

REPO = Path(__file__).resolve().parents[3]
for _p in (str(REPO),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import neo.web.session_worker as sw  # noqa: E402
from neo.domain.app_plugins.slack import gate as slack_gate  # noqa: E402
from neo.core.storage import Store  # noqa: E402

TS = "1790000000.000700"
OWNER = "alex@example.com"
GUEST = "stranger@example.net"


@pytest.fixture()
def store(tmp_path):
    return Store(tmp_path / "state.db")


def _task(store) -> dict:
    tn, _ = store.get_or_create_task(
        thread_ts=TS, session_uuid="u1", conversation_id="C0ONBOARDING",
        local_task_id=TS, user_message="what's the Q1 number?", now=1,
        owner_email=OWNER,
    )
    store.connect_channel(TS, "slack",
                          {"channel": "C0ONBOARDING", "thread_ts": TS},
                          added_by=OWNER)
    return dict(store.get_task(tn))


# --------------------------------------------------------------------------
# 1. When the gate applies at all
# --------------------------------------------------------------------------

def test_the_owner_is_not_screened(store, monkeypatch):
    monkeypatch.setenv("ECHO_SENSITIVITY_GATE", "1")
    assert slack_gate.screen(
        store, _task(store), requester_email=OWNER,
        request_text="q", reply="the answer") is None


def test_a_disabled_gate_screens_nobody(store, monkeypatch):
    monkeypatch.setenv("ECHO_SENSITIVITY_GATE", "0")
    assert slack_gate.screen(
        store, _task(store), requester_email=GUEST,
        request_text="q", reply="the answer") is None


def test_an_unresolved_requester_is_not_the_owner(store):
    """Fail closed: 'we don't know who asked' is never 'the owner asked'."""
    assert slack_gate.is_owner(_task(store), None) is False
    assert slack_gate.is_owner(_task(store), "") is False
    assert slack_gate.is_owner({"owner_email": ""}, OWNER) is False


def test_org_membership_comes_from_the_store(store):
    """The daemon has no Slack client, so 'is this a colleague?' must not
    depend on a network hop at delivery time."""
    assert slack_gate.is_org_member(store, GUEST) is False
    store.upsert_user(email="blair@example.com", name="Blair")
    assert slack_gate.is_org_member(store, "blair@example.com") is True
    assert slack_gate.is_org_member(store, None) is False


# --------------------------------------------------------------------------
# 2-3. What reaches Slack, and what reaches the store
# --------------------------------------------------------------------------

@pytest.fixture()
def worker(store, tmp_path, monkeypatch):
    w = sw.SessionWorker(store=store, manager=MagicMock(),
                         sock_path=str(tmp_path / "x.sock"))
    monkeypatch.setattr(w._es, "_workspace_for", lambda task: tmp_path / "ws",
                        raising=False)
    return w


@pytest.fixture()
def slack(monkeypatch):
    from neo.domain.app_plugins.slack import transmit as slack_transmit

    posts = MagicMock(return_value={"ok": True, "ts": "1.0"})
    monkeypatch.setattr(slack_transmit, "post_chunked", posts)
    monkeypatch.setattr(slack_transmit, "post",
                        MagicMock(return_value={"ok": True, "ts": "1.0"}))
    return posts


def _verdict(monkeypatch, action, reply):
    monkeypatch.setattr(
        slack_gate, "screen",
        lambda *a, **kw: SimpleNamespace(action=action, reply=reply,
                                         verdict=action),
    )


def _deliver(worker, task, monkeypatch, text="Q1 was $100k, Alex's note says…"):
    seen: dict = {}
    from neo.web.routes import tasks as tasks_mod

    def _fake_deliver(store_, task_, final_text, **kw):
        seen["final_text"] = final_text
        seen["skip_mirror_kinds"] = set(kw.get("skip_mirror_kinds") or ())
        return True

    monkeypatch.setattr(tasks_mod, "_deliver_neo_reply", _fake_deliver,
                        raising=False)
    monkeypatch.setattr(worker, "_requester_of", lambda t: GUEST)
    cb = worker._make_deliver(
        task, status_refs={}, group_kinds=set(), turn_started_at=1,
        hb_path=Path("/tmp/nonexistent-hb"), attach_snapshot={},
        attachment_backstop=False, slack_screen=True,
        latest_ask="what's the Q1 number?",
    )
    cb(text)
    return seen


def test_a_blocked_reply_refuses_in_thread(worker, store, slack, monkeypatch):
    _verdict(monkeypatch, "block", None)
    seen = _deliver(worker, _task(store), monkeypatch)
    assert seen["skip_mirror_kinds"] == {"slack"}
    assert seen["final_text"].startswith("Q1 was"), (
        "the store keeps the full reply — the gate shapes what reaches Slack"
    )
    assert slack.call_args.kwargs["text"] == "I can't share that here."


def test_a_shared_reply_is_delivered_redacted(worker, store, slack, monkeypatch):
    _verdict(monkeypatch, "post", "Q1 was $100k.")
    seen = _deliver(worker, _task(store), monkeypatch)
    assert seen["skip_mirror_kinds"] == {"slack"}
    assert slack.call_args.kwargs["text"] == "Q1 was $100k."


def test_a_held_reply_is_parked_and_the_requester_told(
    worker, store, slack, monkeypatch,
):
    _verdict(monkeypatch, "hold", "Q1 was $100k, Alex's note says…")
    task = _task(store)
    seen = _deliver(worker, task, monkeypatch)
    assert seen["skip_mirror_kinds"] == {"slack"}
    assert "check with the owner" in slack.call_args.kwargs["text"]
    rows = [r for r in store.list_resolved_unposted_approvals()]
    assert rows == [], "a held reply is PENDING, not resolved"
    # The hold is on record, with the full text, pinned to this thread.
    import sqlite3

    conn = sqlite3.connect(str(store.db_path))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM pending_approvals WHERE status='pending'").fetchone()
    conn.close()
    assert row["surface"] == "slack_gate"
    assert row["held_reply"] == "Q1 was $100k, Alex's note says…"
    assert row["thread_ts"] == TS and row["channel_id"] == "C0ONBOARDING"
    assert row["requester_id"] == GUEST
    assert row["task_number"] == task["task_number"]


def test_a_hold_that_cannot_be_parked_refuses_instead(
    worker, store, slack, monkeypatch,
):
    """If the row cannot be written there is nothing to release later — so
    the requester must not be told to wait for an approval that will never
    come."""
    _verdict(monkeypatch, "hold", "secret")
    monkeypatch.setattr(slack_gate, "hold_and_notify_owner",
                        lambda *a, **kw: False)
    _deliver(worker, _task(store), monkeypatch)
    assert slack.call_args.kwargs["text"] == "I can't share that here."


def test_an_owner_turn_mirrors_normally(worker, store, slack, monkeypatch):
    """No screen, no suppression: delivery is exactly the unified path."""
    from neo.web.routes import tasks as tasks_mod

    seen: dict = {}

    def _fake_deliver(store_, task_, final_text, **kw):
        seen["skip"] = kw.get("skip_mirror_kinds", "absent")
        return True

    monkeypatch.setattr(tasks_mod, "_deliver_neo_reply", _fake_deliver,
                        raising=False)
    monkeypatch.setattr(worker, "_requester_of", lambda t: OWNER)
    cb = worker._make_deliver(
        _task(store), status_refs={}, group_kinds=set(), turn_started_at=1,
        hb_path=Path("/tmp/nonexistent-hb"), attach_snapshot={},
        attachment_backstop=False, slack_screen=True, latest_ask="q",
    )
    cb("the answer")
    assert seen["skip"] == "absent", (
        "an unscreened turn must call the deliverer exactly as before"
    )
    slack.assert_not_called()


# --------------------------------------------------------------------------
# 4. Two regressions: the OWNER's own DM was screened
#    (turn_requester's None = primary-user semantics, but is_owner fails
#    closed on None), and the screened post carried the raw turn-meta trailer.
# --------------------------------------------------------------------------

def test_a_none_requester_resolves_to_the_task_owner(worker, store, monkeypatch):
    """turn_requester returns None for legacy-author rows — that is
    primary-user semantics, the same unrestricted answer the workspace guard
    acts on. The screen must resolve it to the owner, not treat the owner as
    a stranger."""
    captured: dict = {}

    def _spy_screen(store_, task_, *, requester_email, request_text, reply):
        captured["requester"] = requester_email
        captured["reply"] = reply
        return None

    monkeypatch.setattr(slack_gate, "screen", _spy_screen)
    monkeypatch.setattr(worker, "_requester_of", lambda t: None)
    out = worker._screen_for_slack(
        _task(store), "Up and listening.\n\n[SUMMARY: s]\n[TITLE: t]", "hi")
    assert out is None
    assert captured["requester"] == OWNER
    assert "[SUMMARY" not in captured["reply"], (
        "the gate must judge the text Slack would see, not the raw trailer"
    )


def test_an_ownerless_task_still_fails_closed(worker, store, monkeypatch):
    """No owner on the row + unresolved requester → the gate still screens."""
    captured: dict = {}

    def _spy_screen(store_, task_, *, requester_email, request_text, reply):
        captured["requester"] = requester_email
        return None

    monkeypatch.setattr(slack_gate, "screen", _spy_screen)
    monkeypatch.setattr(worker, "_requester_of", lambda t: None)
    task = _task(store)
    task["owner_email"] = ""
    monkeypatch.setattr(store, "get_task", lambda tn: dict(task))
    worker._screen_for_slack(task, "text", "ask")
    assert captured["requester"] is None


def test_the_screen_judges_the_fresh_task_row(worker, store, monkeypatch):
    """The dict captured at dispatch can predate the owner stamp — the screen
    must refetch so is_owner judges the real row."""
    captured: dict = {}

    def _spy_screen(store_, task_, *, requester_email, request_text, reply):
        captured["owner_on_row"] = task_.get("owner_email")
        return None

    monkeypatch.setattr(slack_gate, "screen", _spy_screen)
    monkeypatch.setattr(worker, "_requester_of", lambda t: GUEST)
    task = _task(store)
    stale = dict(task)
    stale["owner_email"] = ""
    worker._screen_for_slack(stale, "text", "ask")
    assert captured["owner_on_row"] == OWNER


def test_the_trailer_never_reaches_slack(worker, store, slack, monkeypatch):
    _verdict(monkeypatch, "post",
             "Hey, Neo Staging is up and listening.\n\n"
             "[SUMMARY: Avery checking in, no task yet]\n[TITLE: Check In]")
    _deliver(worker, _task(store), monkeypatch)
    assert slack.call_args.kwargs["text"] == (
        "Hey, Neo Staging is up and listening."
    )
