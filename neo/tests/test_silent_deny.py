"""Regression test for silent-deny of non-allowlist Slack users.

The bot must stay silent to strangers: even a "you're not on the
allowlist" reply tells an outsider the bot exists. bot.py::on_message logs a
warning and returns silently, never invoking `say()` or any client API.

This test pins the contract: an unauthenticated Slack event must
produce zero outbound API calls (no reply, no reaction, no DM, no log
that an outsider could observe via Slack metadata).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch


# Force a known allowlist so test is deterministic regardless of .env.
# Set BEFORE importing bot so first-import callers see it; also
# defensively re-poked into bot.ALLOWED_USERS inside each test because
# bot.py reads the env var at module-import time and other tests in the
# same session may have imported bot.py first (with a different env).
# (No import-time env write: the ACL reads ALLOWED_USER_IDS on every call, so
# a module-level assignment leaked into every later test. Each test pins
# bot.ALLOWED_USERS with monkeypatch instead.)

from neo.channels.slack import bot  # noqa: E402

from neo.channels.slack.bot import _is_allowed  # noqa: E402


def _pin_allowlist(monkeypatch):
    """Ensure bot.ALLOWED_USERS is exactly {"UEXAMPLE01"} for this test,
    regardless of what an earlier test's import sequence loaded.

    bot.py reads ALLOWED_USER_IDS at module-import time and caches the
    set in ALLOWED_USERS. Tests can't rely on env-var ordering across a
    full pytest run, so monkeypatch the resolved set directly.
    """
    monkeypatch.setattr(bot, "ALLOWED_USERS", {"UEXAMPLE01"})


def test_is_allowed_accepts_owner(monkeypatch):
    """Alex's UID must be allowed."""
    _pin_allowlist(monkeypatch)
    assert _is_allowed("UEXAMPLE01") is True


def test_is_allowed_rejects_random_user(monkeypatch):
    """Anyone else must be rejected."""
    _pin_allowlist(monkeypatch)
    assert _is_allowed("U_RANDO_42") is False
    assert _is_allowed("UEVILUSER") is False


def test_is_allowed_rejects_empty_user_id(monkeypatch):
    """Empty user (e.g. system events with missing user) must be rejected."""
    _pin_allowlist(monkeypatch)
    assert _is_allowed("") is False
    assert _is_allowed(None) is False  # type: ignore[arg-type]


_READ_ONLY = {"users_info", "auth_test"}


def test_silent_deny_makes_no_outbound_call():
    """End-to-end contract: when on_message receives a non-Alex event, it
    must not post anything or touch any client method (no reply, no reaction).

    We test the silent-deny branch by directly constructing the event flow.
    """
    # Re-import on_message in a way that exposes the inner branch
    from neo.channels.slack import bot as bot_mod
    say = MagicMock()
    client = MagicMock()
    event = {
        "user": "U_RANDO_42",
        "text": "hey can I use this bot?",
        "channel_type": "im",
        "channel": "D_OUTSIDER",
        "ts": "100.0",
    }

    # Patch _is_allowed to return False for the rando (already would, but explicit)
    # D2/S2: there is no injected ``say`` any more — a turn posts through the
    # one Slack door, so silent-deny means nothing crosses THAT.
    with patch.object(bot_mod, "_is_allowed", return_value=False), \
         patch.object(bot_mod.slack_transmit, "post", say):
        bot_mod.on_message(event, client, MagicMock())

    # CRITICAL: zero outbound calls
    assert say.call_count == 0, (
        f"silent-deny violated: posted {say.call_count}x with "
        f"args={say.call_args_list}"
    )
    # Slack client must not be touched either (no reactions_add, no chat_postMessage, etc.)
    # The membership ACL may READ (users_info / auth_test) to decide; it must
    # never WRITE to a stranger (post, react, open a DM).
    writes = [c for c in client.method_calls if c[0] not in _READ_ONLY]
    assert writes == [], f"silent-deny violated: client wrote: {writes}"


def test_app_mention_from_outsider_also_silent():
    """app_mention path also has its own _is_allowed gate."""
    from neo.channels.slack import bot as bot_mod
    say = MagicMock()
    client = MagicMock()
    event = {
        "user": "U_OUTSIDER",
        "text": "<@U0BOT> hey",
        "channel": "C_PUBLIC_CHAN",
        "ts": "200.0",
    }
    with patch.object(bot_mod, "_is_allowed", return_value=False), \
         patch.object(bot_mod.slack_transmit, "post", say):
        bot_mod.on_mention(event, client)

    assert say.call_count == 0
    assert client.method_calls == []


def test_subtype_messages_ignored_before_allowlist_check():
    """bot_message subtype, edits, and channel-join events must short-circuit
    BEFORE the allowlist check — otherwise the bot would log warnings on
    every Slack housekeeping event."""
    from neo.channels.slack import bot as bot_mod
    say = MagicMock()
    client = MagicMock()

    for subtype_event in [
        {"subtype": "message_changed", "user": "UEXAMPLE01"},
        {"bot_id": "B0SOMEONE", "user": "UEXAMPLE01"},
        {"channel_type": "channel", "user": "UEXAMPLE01"},  # not im
    ]:
        with patch.object(bot_mod.slack_transmit, "post", say):
            bot_mod.on_message(subtype_event, client, MagicMock())

    assert say.call_count == 0
    assert client.method_calls == []
