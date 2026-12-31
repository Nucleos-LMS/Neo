"""Reaction-poll walks thread replies, not just top-level messages.

Why: Alex trash-reacted on Neo's reply INSIDE
his @-mention thread in #onboarding. The reaction-poll used
`conversations.history` which only returns top-level messages, so
the bot-authored thread reply was invisible. New behavior: when a
top-level message has reply_count > 0, the poll fetches the thread
via `conversations.replies` and scans each bot-authored reply for
trigger reactions.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

from neo.channels.slack.bot import _reaction_poll_scan_channel  # noqa: E402


def _msg(*, ts, user=None, bot_id=None, reactions=None, reply_count=0):
    out = {"ts": ts}
    if user:
        out["user"] = user
    if bot_id:
        out["bot_id"] = bot_id
    if reactions:
        out["reactions"] = reactions
    if reply_count:
        out["reply_count"] = reply_count
    return out


def _make_client(*, history_msgs, replies_by_parent):
    client = MagicMock()
    client.conversations_history.return_value = {"messages": history_msgs}

    def _replies(channel, ts, limit):
        replies = replies_by_parent.get(ts, [])
        return {"messages": replies}

    client.conversations_replies.side_effect = lambda channel, ts, limit: _replies(
        channel, ts, limit,
    )
    return client


def test_scan_catches_wastebasket_on_bot_thread_reply():
    """The actual production incident: Alex's @-mention parent + Neo's
    bot-authored reply inside it. Trash on the reply must dispatch."""
    parent = _msg(ts="100.0", user="UOWNER", reply_count=2)
    bot_reply = _msg(
        ts="101.5", user="UEXAMPLEBOT",
        reactions=[{"name": "wastebasket", "count": 1, "users": ["UOWNER"]}],
    )
    other_reply = _msg(ts="102.0", user="UOWNER")

    client = _make_client(
        history_msgs=[parent],
        replies_by_parent={"100.0": [parent, bot_reply, other_reply]},
    )

    dispatched = []
    _, count = _reaction_poll_scan_channel(
        client, channel_id="C0SHARED", channel_type="public_channel",
        last_ts=0.0, bot_user_id="UEXAMPLEBOT",
        process_fn=dispatched.append, claim_fn=lambda *a, **k: True,
    )

    assert count == 1
    assert dispatched[0]["item"]["ts"] == "101.5"
    assert dispatched[0]["reaction"] == "wastebasket"


def test_scan_ignores_reaction_on_user_thread_reply_not_bot():
    """A trash reaction on a HUMAN's reply MUST NOT dispatch."""
    parent = _msg(ts="100.0", user="UOWNER", reply_count=2)
    bot_reply = _msg(ts="101.5", user="UEXAMPLEBOT")
    human_reply = _msg(
        ts="102.0", user="UOTHER",
        reactions=[{"name": "wastebasket", "count": 1, "users": ["UOWNER"]}],
    )

    client = _make_client(
        history_msgs=[parent],
        replies_by_parent={"100.0": [parent, bot_reply, human_reply]},
    )
    _, count = _reaction_poll_scan_channel(
        client, channel_id="C0SHARED", channel_type="public_channel",
        last_ts=0.0, bot_user_id="UEXAMPLEBOT",
        process_fn=lambda evt: None, claim_fn=lambda *a, **k: True,
    )
    assert count == 0


def test_scan_skips_threads_with_no_replies():
    """Cost gate: reply_count=0 must NOT trigger conversations.replies."""
    parent = _msg(ts="100.0", user="UOWNER", reply_count=0)
    client = _make_client(history_msgs=[parent], replies_by_parent={})
    _reaction_poll_scan_channel(
        client, channel_id="C0SHARED", channel_type="public_channel",
        last_ts=0.0, bot_user_id="UEXAMPLEBOT",
        process_fn=lambda evt: None, claim_fn=lambda *a, **k: True,
    )
    client.conversations_replies.assert_not_called()


def test_scan_walks_replies_when_reply_count_positive():
    parent = _msg(ts="100.0", user="UOWNER", reply_count=1)
    bot_reply = _msg(ts="101.5", user="UEXAMPLEBOT")
    client = _make_client(
        history_msgs=[parent],
        replies_by_parent={"100.0": [parent, bot_reply]},
    )
    _reaction_poll_scan_channel(
        client, channel_id="C0SHARED", channel_type="public_channel",
        last_ts=0.0, bot_user_id="UEXAMPLEBOT",
        process_fn=lambda evt: None, claim_fn=lambda *a, **k: True,
    )
    client.conversations_replies.assert_called_once()


def test_scan_handles_replies_api_failure_gracefully():
    """conversations.replies errors must not crash the tick."""
    parent_a = _msg(ts="100.0", user="UOWNER", reply_count=1)
    parent_b = _msg(ts="200.0", user="UOWNER", reply_count=1)
    bot_reply_b = _msg(
        ts="201.5", user="UEXAMPLEBOT",
        reactions=[{"name": "wastebasket", "count": 1, "users": ["UOWNER"]}],
    )

    client = MagicMock()
    client.conversations_history.return_value = {
        "messages": [parent_a, parent_b],
    }

    def _replies(channel, ts, limit):
        if ts == "100.0":
            raise RuntimeError("simulated API failure")
        return {"messages": [parent_b, bot_reply_b]}

    client.conversations_replies.side_effect = lambda channel, ts, limit: _replies(
        channel, ts, limit,
    )

    dispatched = []
    _, count = _reaction_poll_scan_channel(
        client, channel_id="C0SHARED", channel_type="public_channel",
        last_ts=0.0, bot_user_id="UEXAMPLEBOT",
        process_fn=dispatched.append, claim_fn=lambda *a, **k: True,
    )

    assert count == 1
    assert dispatched[0]["item"]["ts"] == "201.5"
