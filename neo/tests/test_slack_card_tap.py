"""D2/S4 — what the Slack process does with a tap (and what it never does).

The tap handler carries a tap. It does not decide that an approval happened,
does not name the human, and does not reach a provider credential: it forwards
the Slack user id Slack stamped on the interaction to the loopback route on
the web app, which resolves the identity itself and arms the same
``_send_task_draft`` the web Send button arms.

Pinned:
  1. The forwarded payload carries the card AND the Slack user id — and
     nothing resembling an email, so this process cannot name the sender.
  2. On success the button is removed from the message in place; a live Send
     on something already sent is how a double-send happens.
  3. Every failure says WHY in the thread — an unverifiable tapper, a refused
     send, an unreachable Neo. A card that silently does nothing is worse
     than a refusal.
  4. A garbled or unattributed interaction is dropped, not guessed at.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO = Path(__file__).resolve().parents[2]

from neo.domain.app_plugins.slack import cards as slack_cards  # noqa: E402


@pytest.fixture()
def bot(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
    import importlib
    return importlib.import_module("neo.channels.slack.bot")


def _payload(*, value=None, user="U_OWNER"):
    card = slack_cards.blocks_for(
        kind="draft", task_number=42, draft_id="AAMk-1",
        meta={"type": "email", "subject": "Q1"},
    )
    if value is None:
        value = slack_cards.action_value(42, "AAMk-1", "mark-1")
    return {
        "user": {"id": user},
        "channel": {"id": "D0EXAMPLE01"},
        "message": {"ts": "100.5", "thread_ts": "100.0", **card},
        "actions": [{"action_id": slack_cards.SEND_ACTION_ID, "value": value}],
    }


@pytest.fixture()
def wired(bot, monkeypatch):
    """Intercept the loopback POST, chat.update and the thread reply."""
    posts: list[tuple] = []
    updates: list[dict] = []
    replies: list[str] = []

    monkeypatch.setattr(bot, "_resolve_requester_email",
                        lambda uid: "alex@example.com")
    monkeypatch.setattr(bot, "_is_allowed", lambda uid, client=None: uid != "U_GONE")
    monkeypatch.setattr(
        bot.slack_api, "update_message",
        lambda ch, ts, text, blocks=None: (
            updates.append({"channel": ch, "ts": ts, "text": text,
                            "blocks": blocks}) or True),
    )
    monkeypatch.setattr(
        bot.slack_transmit, "post",
        lambda **kw: (replies.append(kw.get("text") or ""),
                      {"ok": True, "ts": "1.0"})[1],
    )

    def _set_response(resp):
        monkeypatch.setattr(
            bot, "_post_internal",
            lambda path, payload, **kw: (posts.append((path, payload)), resp)[1],
        )

    _set_response({"ok": True, "approved_by": "alex@example.com"})
    return type("W", (), {
        "posts": posts, "updates": updates, "replies": replies,
        "set_response": staticmethod(_set_response),
    })


def test_a_tap_forwards_the_card_and_the_slack_user_id(bot, wired):
    bot._dispatch_card_action(_payload(), MagicMock())
    assert len(wired.posts) == 1
    path, payload = wired.posts[0]
    assert path == "/internal/slack/card-action"
    assert payload == {"task_number": 42, "draft_id": "AAMk-1", "shown": "mark-1",
                       "slack_user_id": "U_OWNER"}
    blob = repr(payload)
    assert "@" not in blob, (
        "this process must not name the human — the host resolves the id"
    )


def test_a_card_from_before_the_mark_says_so_to_neo(bot, wired):
    bot._dispatch_card_action(_payload(value='{"t":42,"d":"AAMk-1"}'), MagicMock())
    assert wired.posts[0][1]["shown"] == ""


def test_a_press_by_somebody_not_let_in_reaches_nothing(bot, wired):
    bot._dispatch_card_action(_payload(user="U_GONE"), MagicMock())
    assert wired.posts == [] and wired.updates == [] and wired.replies == []


def test_a_share_press_by_somebody_not_let_in_decides_nothing(bot, wired, monkeypatch):
    looked = []
    monkeypatch.setattr(bot, "store", type("S", (), {
        "get_pending_approval": staticmethod(lambda r: looked.append(r))})())
    bot._resolve_share_approval(_payload(value="req-1", user="U_GONE"), MagicMock(), approve=True)
    assert looked == []


def test_a_tap_forwards_the_mark_of_the_card_it_was_on(bot, wired):
    value = slack_cards.action_value(42, "AAMk-1", "f00d")
    bot._dispatch_card_action(_payload(value=value), MagicMock())
    assert wired.posts[0][1]["shown"] == "f00d"


def test_a_sent_card_loses_its_button_in_place(bot, wired):
    bot._dispatch_card_action(_payload(), MagicMock())
    assert len(wired.updates) == 1
    up = wired.updates[0]
    assert up["channel"] == "D0EXAMPLE01" and up["ts"] == "100.5"
    assert not any(b.get("type") == "actions" for b in up["blocks"])
    assert "alex@example.com" in str(up["blocks"])
    assert wired.replies == [], "a settled card needs no second message"


def test_an_unverifiable_tapper_is_told_so(bot, wired):
    wired.set_response({"ok": False, "error": "unknown_user"})
    bot._dispatch_card_action(_payload(user="U_STRANGER"), MagicMock())
    assert wired.updates == [], "the card stays live — nothing was sent"
    assert len(wired.replies) == 1
    assert "couldn't verify who you are" in wired.replies[0]


def test_a_refused_send_says_why(bot, wired):
    wired.set_response({"ok": False, "error": "send_failed",
                        "detail": "mailbox offline"})
    bot._dispatch_card_action(_payload(), MagicMock())
    assert wired.updates == []
    assert "mailbox offline" in wired.replies[0]


def test_an_unreachable_echo_is_not_a_refusal(bot, wired):
    wired.set_response(None)
    bot._dispatch_card_action(_payload(), MagicMock())
    assert wired.updates == []
    assert "couldn't reach Neo" in wired.replies[0]


@pytest.mark.parametrize("payload", [
    {"user": {"id": "U_OWNER"}, "actions": [{"value": "garbage"}]},
    {"user": {"id": "U_OWNER"}, "actions": []},
])
def test_a_garbled_interaction_is_dropped(bot, wired, payload):
    bot._dispatch_card_action(payload, MagicMock())
    assert wired.posts == [] and wired.replies == [] and wired.updates == []


def test_an_unattributed_interaction_is_dropped(bot, wired):
    p = _payload()
    p["user"] = {}
    bot._dispatch_card_action(p, MagicMock())
    assert wired.posts == [], "no Slack user id, no tap"
