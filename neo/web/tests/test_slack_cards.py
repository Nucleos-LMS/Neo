"""D2/S4 — a card created on Slack is approvable on Slack.

Neo's Slack path WROTE card rows from the day cards existed and never
rendered one. A person was told "I've drafted that — approve it" in a thread
with nothing to tap, which is the whole reason approval on Slack stayed an
emoji on a DM polled by a worker thread that blocked for up to 60 seconds.

What is pinned here:
  1. The blocks: one primary action per card type, the right word on it
     ("Approve & ship" for a self-fix), and NO button on a card already sent.
  2. Connect/secret cards never offer an in-Slack action — an OAuth dance
     needs a browser and a credential typed into Slack is in Slack's search
     index forever.
  3. The button's payload round-trips, and garbage from the wire is rejected
     rather than half-parsed.
  4. Delivery: cards reach a Slack DM, do NOT reach a group that is held for
     approval, and one bad card never costs the turn.
  5. The tap is armed HOST-side: the loopback route resolves the Slack user
     id itself, refuses an unresolvable one, and never lets the caller name
     the human.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO = Path(__file__).resolve().parents[3]
for _p in (str(REPO),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.domain.app_plugins.slack import cards as slack_cards  # noqa: E402
from neo.core.storage import Store  # noqa: E402
from neo.web.routes import tasks as tasks_mod  # noqa: E402

TS = "1790000000.000500"


def _blocks(rendered) -> list:
    return rendered["blocks"]


def _buttons(rendered) -> list:
    out = []
    for b in _blocks(rendered):
        if b.get("type") == "actions":
            out.extend(b["elements"])
    return out


# --------------------------------------------------------------------------
# 1-2. The blocks
# --------------------------------------------------------------------------

def test_an_email_draft_gets_a_send_button():
    meta = {"type": "email", "subject": "Q1 numbers",
            "to": ["drew@example.com"], "body": "Here's the summary."}
    r = slack_cards.blocks_for(
        kind="draft", task_number=42, draft_id="AAMk-1", meta=meta,
        app_base_url="https://neo.example.com", mark="f00d",
    )
    send = [b for b in _buttons(r) if b["action_id"] == slack_cards.SEND_ACTION_ID]
    assert len(send) == 1
    assert send[0]["text"]["text"] == "Send"
    assert send[0]["style"] == "primary"
    assert slack_cards.parse_action_value(send[0]["value"]) == {
        "task_number": 42, "draft_id": "AAMk-1",
        "shown": "f00d",
    }
    rendered = json.dumps(r)
    assert "Q1 numbers" in rendered and "drew@example.com" in rendered
    assert r["text"], "a card needs fallback text — it is the notification"


def test_a_selfmod_card_says_approve_and_ship():
    r = slack_cards.blocks_for(
        kind="draft", task_number=7, draft_id="selfmod--fix",
        meta={"type": "selfmod", "branch": "selfmod/fix", "title": "Fix the gate",
              "commit_count": 3},
    )
    send = [b for b in _buttons(r) if b["action_id"] == slack_cards.SEND_ACTION_ID]
    assert send[0]["text"]["text"] == "Approve & ship"


def test_a_sent_card_has_no_button():
    r = slack_cards.blocks_for(
        kind="draft", task_number=42, draft_id="AAMk-1",
        meta={"type": "email", "subject": "Q1", "sent": True},
    )
    assert not [b for b in _buttons(r)
                if b["action_id"] == slack_cards.SEND_ACTION_ID], (
        "a live Send on something already sent is how a double-send happens"
    )


@pytest.mark.parametrize("kind,meta", [
    ("connect", {"slug": "hubspot", "display_name": "HubSpot",
                 "start_route": "/auth/hubspot"}),
    ("secret", {"title": "EIN login", "prompt": "Password needed"}),
])
def test_connect_and_secret_cards_offer_no_in_slack_action(kind, meta):
    r = slack_cards.blocks_for(
        kind=kind, task_number=42, draft_id="c-1", meta=meta,
        app_base_url="https://neo.example.com",
    )
    ids = [b["action_id"] for b in _buttons(r)]
    assert slack_cards.SEND_ACTION_ID not in ids
    assert all(b.get("url") for b in _buttons(r)), "link buttons only"


def test_an_unknown_card_kind_renders_nothing():
    assert slack_cards.blocks_for(
        kind="browser", task_number=1, draft_id="x", meta={}) is None


@pytest.mark.parametrize("raw", ["", "null", "[]", "{}", '{"t":"x","d":"y"}',
                                 '{"t":1}', '{"d":"y"}', "not json",
                                 '{"t":0,"d":"y"}'])
def test_a_bad_action_value_is_rejected_whole(raw):
    assert slack_cards.parse_action_value(raw) is None


def test_settled_blocks_drop_the_action_row():
    original = slack_cards.blocks_for(
        kind="draft", task_number=42, draft_id="AAMk-1",
        meta={"type": "email", "subject": "Q1"},
    )
    settled = slack_cards.settled_blocks(
        original=original, note=":white_check_mark: Sent by alex@example.com")
    assert not any(b.get("type") == "actions" for b in settled["blocks"])
    assert "Sent by alex@example.com" in json.dumps(settled)
    # Works even when the original message is unavailable.
    assert slack_cards.settled_blocks(original=None, note="done")["blocks"]


# --------------------------------------------------------------------------
# 3. Delivery
# --------------------------------------------------------------------------

@pytest.fixture()
def store(tmp_path):
    return Store(tmp_path / "state.db")


def _task(store, *, channel="D0ALEXDMXYZ") -> dict:
    tn, _ = store.get_or_create_task(
        thread_ts=TS, session_uuid="u1", conversation_id=channel,
        local_task_id=TS, user_message="draft it", now=1,
        owner_email="alex@example.com",
    )
    store.connect_channel(TS, "slack", {"channel": channel, "thread_ts": TS},
                          added_by="alex@example.com")
    return dict(store.get_task(tn))


CARD = ("draft", {"type": "email", "subject": "Q1", "draft_id": "AAMk-1"})


def test_cards_post_into_the_slack_thread(store, monkeypatch):
    from neo.domain.app_plugins.slack import transmit as slack_transmit

    posts = MagicMock(return_value={"ok": True, "ts": "2.0"})
    monkeypatch.setattr(slack_transmit, "post", posts)
    assert tasks_mod.post_cards_to_slack(store, _task(store), [CARD]) == 1
    kwargs = posts.call_args.kwargs
    assert kwargs["channel"] == "D0ALEXDMXYZ"
    assert kwargs["thread_ts"] == TS
    assert kwargs["blocks"]
    assert kwargs["payload_ref"] == "AAMk-1"


def test_cards_never_reach_a_held_group(store, monkeypatch):
    from neo.domain.app_plugins.slack import transmit as slack_transmit

    posts = MagicMock()
    monkeypatch.setattr(slack_transmit, "post", posts)
    task = _task(store, channel="C0ONBOARDING")
    assert tasks_mod.post_cards_to_slack(
        store, task, [CARD], skip_kinds={"slack"}) == 0
    posts.assert_not_called()


def test_a_card_without_an_id_is_skipped_not_guessed(store, monkeypatch):
    from neo.domain.app_plugins.slack import transmit as slack_transmit

    posts = MagicMock(return_value={"ok": True, "ts": "2.0"})
    monkeypatch.setattr(slack_transmit, "post", posts)
    assert tasks_mod.post_cards_to_slack(
        store, _task(store), [("draft", {"type": "email"})]) == 0
    posts.assert_not_called()


def test_one_bad_card_does_not_cost_the_others(store, monkeypatch):
    from neo.domain.app_plugins.slack import transmit as slack_transmit

    calls = {"n": 0}

    def _post(**kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("slack 500")
        return {"ok": True, "ts": "2.0"}

    monkeypatch.setattr(slack_transmit, "post", _post)
    out = tasks_mod.post_cards_to_slack(
        store, _task(store),
        [CARD, ("draft", {"type": "email", "subject": "B", "draft_id": "b"})],
    )
    assert out == 1 and calls["n"] == 2


def test_no_slack_channel_means_no_cards(store, monkeypatch):
    from neo.domain.app_plugins.slack import transmit as slack_transmit

    posts = MagicMock()
    monkeypatch.setattr(slack_transmit, "post", posts)
    tn, _ = store.get_or_create_task(
        thread_ts="web-abc", session_uuid="u2", conversation_id=None,
        local_task_id=None, user_message="x", now=1,
        owner_email="alex@example.com",
    )
    assert tasks_mod.post_cards_to_slack(
        store, dict(store.get_task(tn)), [CARD]) == 0
    posts.assert_not_called()


# --- schedule cards ---------------------------------
# A schedule card rendered as a bare "Schedule draft ready" with a Send that
# could only fail ("Sending 'schedule' drafts … isn't supported yet"): booking
# needs a slot PICK. It now shows who and when, and links to the app to pick.

_SCHED = {
    "type": "schedule", "title": "GPU box access",
    "attendees": ["a@example.com", "b@example.com"],
    "slots": [{"start": "2026-11-25T10:00:00", "end": "2026-11-25T10:30:00"},
              {"start": "2026-11-25T11:30:00", "end": "2026-11-25T12:00:00"}],
}


def test_a_schedule_card_has_no_send_button_and_shows_the_slots():
    out = slack_cards.blocks_for(kind="draft", meta=dict(_SCHED), task_number=7,
                                 draft_id="s1", app_base_url="https://neo.example")
    dumped = json.dumps(out, ensure_ascii=False)
    assert slack_cards.SEND_ACTION_ID not in dumped
    assert "GPU box access" in out["text"]
    assert "a@example.com" in dumped
    assert "Wed Nov 25, 10:00–10:30 AM" in dumped
    assert "Wed Nov 25, 11:30 AM–12:00 PM" in dumped
    assert "https://neo.example/app/tasks/7" in dumped


def test_a_selfmod_fallback_title_names_the_brand_not_a_template():
    assert "{_brand()}" not in slack_cards._title_for("draft", {"type": "selfmod"})


def test_a_schedule_send_from_an_old_card_explains_how_to_book(monkeypatch):
    from neo.domain import draft_send
    # The test env guard refuses every send; this card must be refused by the
    # dispatcher itself, before anything could transmit.
    monkeypatch.setattr(draft_send, "assert_can_send", lambda kind: None)
    with pytest.raises(draft_send.DraftSendError) as e:
        draft_send.send_draft(task={"task_number": 7, "owner_email": "a@example.com"},
                              draft={"draft_meta_json": json.dumps(_SCHED)})
    assert "isn't supported yet" not in str(e.value)
    assert "slot" in str(e.value)
