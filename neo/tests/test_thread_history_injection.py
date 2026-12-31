"""Regression tests for thread-history injection.

Real attempt being replicated: thread 1700001000.001100 in Neo DM.
Alex's Slack channel service was restarted mid-thread, killing the spawned
Claude subprocess. The next message into the same thread reused the
session UUID via --resume, but the underlying session was dead, so a
fresh Claude spawned with NO context and replied "What were we working
on? This thread doesn't have prior context loaded".

The fix in bot.py::_fetch_thread_history_for_prompt fetches recent
Slack thread history and prepends it to the prompt so killed sessions
can self-heal regardless of whether resume succeeds.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock


from neo.channels.slack.bot import _fetch_thread_history_for_prompt  # noqa: E402


def _msg(text: str, ts: str, *, is_bot: bool = False) -> dict:
    m = {"text": text, "ts": ts}
    if is_bot:
        m["bot_id"] = "B0BOTID"
    return m


def test_history_includes_prior_messages_oldest_first():
    """Replicates the dead-thread case: prior history must reach Claude."""
    client = MagicMock()
    client.conversations_replies.return_value = {
        "messages": [
            _msg("hey, can you draft an email to ashby", "1.0"),
            _msg("Sure — what's the topic?", "2.0", is_bot=True),
            _msg("the launch scheduling thread we discussed", "3.0"),
        ]
    }
    out = _fetch_thread_history_for_prompt(
        client, channel="D0EXAMPLE01", thread_ts="1.0", exclude_ts="9.0"
    )
    assert "Prior thread history" in out
    assert "Alex: hey, can you draft an email to ashby" in out
    assert "Echo: Sure — what's the topic?" in out
    assert "Alex: the launch scheduling thread we discussed" in out
    # Order must be chronological (matches Slack's conversations.replies API)
    assert out.index("draft an email") < out.index("Sure") < out.index("launch scheduling")


def test_history_excludes_current_message():
    """The message we're about to process must be filtered out so it isn't
    duplicated as both 'history' and 'latest message'."""
    client = MagicMock()
    client.conversations_replies.return_value = {
        "messages": [
            _msg("first", "1.0"),
            _msg("CURRENT - exclude me", "2.0"),
        ]
    }
    out = _fetch_thread_history_for_prompt(
        client, channel="D", thread_ts="1.0", exclude_ts="2.0"
    )
    assert "first" in out
    assert "CURRENT" not in out


def test_history_returns_empty_when_no_prior_messages():
    """Single-message threads (or fetch errors) must return empty string,
    not 'Prior thread history:\\n' with nothing under it."""
    client = MagicMock()
    client.conversations_replies.return_value = {
        "messages": [_msg("only one", "1.0")]
    }
    out = _fetch_thread_history_for_prompt(
        client, channel="D", thread_ts="1.0", exclude_ts="1.0"
    )
    assert out == ""


def test_history_handles_slack_api_failure_gracefully():
    """If conversations.replies raises, we must not propagate — Claude
    should still get the latest message even if history fetch fails."""
    client = MagicMock()
    client.conversations_replies.side_effect = Exception("rate limited")
    out = _fetch_thread_history_for_prompt(
        client, channel="D", thread_ts="1.0", exclude_ts="2.0"
    )
    assert out == ""


def test_history_falls_back_to_blocks_when_text_empty():
    """Shared messages have empty top-level text but content in blocks.
    Replicates the Blair shared-thread case from this session."""
    client = MagicMock()
    client.conversations_replies.return_value = {
        "messages": [
            {
                "text": "",
                "ts": "1.0",
                "blocks": [
                    {"type": "rich_text", "elements": [
                        {"type": "rich_text_section", "elements": [
                            {"type": "text", "text": "shared message body"}
                        ]}
                    ]}
                ],
            }
        ]
    }
    out = _fetch_thread_history_for_prompt(
        client, channel="D", thread_ts="1.0", exclude_ts="9.0"
    )
    assert "shared message body" in out


def test_history_strips_bot_mentions(monkeypatch):
    """`<@U123BOT> hey` should become `hey` so the model doesn't see
    angle-bracket noise. Only the BOT's own mention, so
    the test names which uid is the bot."""
    from neo.channels.slack import bot as _bot
    monkeypatch.setattr(_bot, "_self_user_ids", lambda: {"U0BOTID"})
    client = MagicMock()
    client.conversations_replies.return_value = {
        "messages": [_msg("<@U0BOTID> can you check this?", "1.0")]
    }
    out = _fetch_thread_history_for_prompt(
        client, channel="D", thread_ts="1.0", exclude_ts="9.0"
    )
    assert "<@U0BOTID>" not in out
    assert "can you check this?" in out


def test_history_keeps_a_leading_third_party_mention(monkeypatch):
    """A leading mention of someone ELSE is the message's subject
    ("<@U0VICTIM> DM them this") and must reach the model intact."""
    from neo.channels.slack import bot as _bot
    monkeypatch.setattr(_bot, "_self_user_ids", lambda: {"U0BOTID"})
    client = MagicMock()
    client.conversations_replies.return_value = {
        "messages": [_msg("<@U0BOTID> <@U0VICTIM> DM them this", "1.0")]
    }
    out = _fetch_thread_history_for_prompt(
        client, channel="D", thread_ts="1.0", exclude_ts="9.0"
    )
    assert "<@U0BOTID>" not in out
    assert "<@U0VICTIM> DM them this" in out


# --------------------------------------------------------------------------- #
# Author fidelity                                                              #
# --------------------------------------------------------------------------- #
#
# Every human in a Slack thread used to come back as the literal "Alex". On a
# DM that was right; in a channel it reported other people's words as the
# owner's. Resolve the uid instead.

import pytest  # noqa: E402

from neo.channels.slack.bot import OWNER_USER_IDS, _fetch_thread_messages, _slack_author_name  # noqa: E402
from neo.channels.slack import bot as bot_mod  # noqa: E402

_OWNER = next(iter(OWNER_USER_IDS))


@pytest.fixture(autouse=True)
def _clear_author_cache():
    bot_mod._THREAD_AUTHOR_CACHE.clear()
    yield
    bot_mod._THREAD_AUTHOR_CACHE.clear()


class _Directory:
    """Slack client double whose users_info knows a few people."""

    def __init__(self, people=None, fail=False):
        self.people = people or {}
        self.fail = fail
        self.lookups = []

    def users_info(self, user=None, **kw):
        self.lookups.append(user)
        if self.fail:
            raise RuntimeError("ratelimited")
        return {"user": {"real_name": self.people.get(user, "")}}


def test_each_human_renders_as_themselves():
    client = _Directory({"U_SKYLER": "Finley Example", "U_FINLEY": "Blair Example"})
    client.conversations_replies = lambda **kw: {"messages": [
        {"text": "the pipeline is red", "ts": "1.0", "user": _OWNER},
        {"text": "looking", "ts": "2.0", "bot_id": "B0BOTID"},
        {"text": "I opened a ticket", "ts": "3.0", "user": "U_FINLEY"},
        {"text": "I have retriggered it", "ts": "4.0", "user": "U_SKYLER"},
    ]}
    out = _fetch_thread_messages(client, "C1", "1.0")
    assert out == [
        {"author": "Alex", "text": "the pipeline is red"},
        {"author": "Echo", "text": "looking"},
        {"author": "Blair Example", "text": "I opened a ticket"},
        {"author": "Finley Example", "text": "I have retriggered it"},
    ]


def test_a_name_is_looked_up_once_per_process():
    client = _Directory({"U_SKYLER": "Finley Example"})
    client.conversations_replies = lambda **kw: {"messages": [
        {"text": "a", "ts": "1.0", "user": "U_SKYLER"},
        {"text": "b", "ts": "2.0", "user": "U_SKYLER"},
        {"text": "c", "ts": "3.0", "user": "U_SKYLER"},
    ]}
    assert [m["author"] for m in _fetch_thread_messages(client, "C1", "0.0")] == (
        ["Finley Example"] * 3)
    assert client.lookups == ["U_SKYLER"]


def test_a_message_with_no_user_id_is_still_owner():
    """Single-user back-compat: nothing to resolve, so nothing changes. (The
    older tests in this file all take this path.)"""
    assert _slack_author_name(_Directory(), "") == "Alex"
    assert _slack_author_name(_Directory(), None) == "Alex"


def test_the_owner_is_never_looked_up():
    client = _Directory()
    assert _slack_author_name(client, _OWNER) == "Alex"
    assert client.lookups == []


def test_an_unresolvable_uid_is_not_claimed_to_be_owner():
    """A uid that is NOT an owner id is KNOWN not to be Alex. Falling back to
    the uid reads poorly; falling back to "Alex" is the bug itself. Nor is a
    transient failure cached — the next turn retries."""
    client = _Directory(fail=True)
    assert _slack_author_name(client, "U_SKYLER") == "U_SKYLER"
    assert "U_SKYLER" not in bot_mod._THREAD_AUTHOR_CACHE

    ok = _Directory({"U_SKYLER": "Finley Example"})
    assert _slack_author_name(ok, "U_SKYLER") == "Finley Example"


def test_a_profile_with_no_name_falls_back_to_the_uid():
    assert _slack_author_name(_Directory({"U_X": ""}), "U_X") == "U_X"


# --------------------------------------------------------------------------- #
# Author fidelity, part 2: the ROUTER feed                        #
# --------------------------------------------------------------------------- #
#
# _fetch_thread_messages_for_router kept flattening humans to "Alex" after the
# context feed above was fixed. The router decides whether a new DM continues
# an old thread, so in a shared channel it was comparing one person's message
# against a history that claimed to be the owner's.

from neo.channels.slack.bot import _fetch_thread_messages_for_router  # noqa: E402


def test_the_router_feed_names_each_human():
    client = _Directory({"U_SKYLER": "Finley Example", "U_FINLEY": "Blair Example"})
    client.conversations_replies = lambda **kw: {"messages": [
        {"text": "pipeline is red", "ts": "1.0", "user": _OWNER},
        {"text": "looking", "ts": "2.0", "bot_id": "B0BOTID"},
        {"text": "I opened a ticket", "ts": "3.0", "user": "U_FINLEY"},
        {"text": "I have retriggered it", "ts": "4.0", "user": "U_SKYLER"},
    ]}
    out = _fetch_thread_messages_for_router(client, "C1", "1.0")
    assert out == [
        {"author": "Alex", "text": "pipeline is red", "bot": False},
        {"author": "Echo", "text": "looking", "bot": True},
        {"author": "Blair Example", "text": "I opened a ticket", "bot": False},
        {"author": "Finley Example", "text": "I have retriggered it",
         "bot": False},
    ]


def test_the_router_feed_shares_the_one_name_cache():
    """Same resolver, same per-process cache as the context feed — a router
    sweep over 20 candidate threads must not re-ask Slack for every row."""
    client = _Directory({"U_SKYLER": "Finley Example"})
    client.conversations_replies = lambda **kw: {"messages": [
        {"text": "a", "ts": "1.0", "user": "U_SKYLER"},
        {"text": "b", "ts": "2.0", "user": "U_SKYLER"},
    ]}
    _fetch_thread_messages_for_router(client, "C1", "1.0")
    _fetch_thread_messages_for_router(client, "C1", "1.0")
    assert client.lookups == ["U_SKYLER"]


def test_a_router_row_with_no_uid_is_still_owner():
    client = _Directory()
    client.conversations_replies = lambda **kw: {"messages": [
        {"text": "legacy row", "ts": "1.0"},
    ]}
    out = _fetch_thread_messages_for_router(client, "C1", "1.0")
    assert out == [{"author": "Alex", "text": "legacy row", "bot": False}]
