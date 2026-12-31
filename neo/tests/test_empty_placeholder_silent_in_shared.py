"""Bot must NOT post the '(empty message — send some text…)' placeholder
in shared channels.

Why: Alex @-mentioned Neo in #onboarding (a shared
channel) with no body text — likely an @-completion that auto-sent. The
placeholder reply landed in front of the team. Alex deleted his original
message; Neo's placeholder reply orphaned itself on the deleted parent
and stayed visible as noise.

In DMs the placeholder is fine — there's no audience and the nudge is
useful. In shared channels (mpim / private_channel / channel), the empty
mention should be silently ignored.

The contract pinned here:

  * channel_type == 'im'           → placeholder posted (DM, useful)
  * channel_type in {mpim, channel, private_channel} → SILENT (no say())
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest


# Import the module-level _process directly. We don't want to import the Slack
# bot module at module level because it has side
# effects on import (Slack Bolt app construction). Instead we'll
# monkeypatch via sys.modules so the test only exercises the small empty-
# branch slice we care about.


@pytest.fixture
def import_bot(monkeypatch):
    """Import bot once per test session, providing the env vars its
    module-level setup needs and stubbing out the Slack Bolt app so we
    don't open sockets in unit tests."""
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
    monkeypatch.setenv("ALLOWED_SLACK_USER_IDS", "UEXAMPLE01")
    import importlib
    return importlib.import_module("neo.channels.slack.bot")


def _patch_door(bot, monkeypatch):
    """Capture what the turn would post. D2/S2 removed the injected ``say``:
    _process builds its own sender over ``slack_transmit.post``, so the door
    is what a test watches."""
    posts = MagicMock(return_value={"ok": True, "ts": "1.0"})
    monkeypatch.setattr(bot.slack_transmit, "post", posts)
    return posts


def _empty_event(*, channel_type: str, channel: str = "C0SHARED"):
    return {
        "user": "UEXAMPLE01",
        "channel": channel,
        "channel_type": channel_type,
        "ts": "1700011000.011100",
        "text": "",
    }


def test_empty_message_in_dm_posts_placeholder(import_bot, monkeypatch):
    """DM: placeholder IS posted (preserves the existing useful nudge)."""
    bot = import_bot
    say = _patch_door(bot, monkeypatch)
    client = MagicMock()
    # Prevent the rest of _process from running things we don't care about.
    # Stub out anything _process touches before the empty-check.
    monkeypatch.setattr(bot, "_extract_text_from_event", lambda e: "")
    monkeypatch.setattr(bot, "_strip_mentions", lambda t: t)
    # _download_slack_image_files returns list[str] (no images here).
    monkeypatch.setattr(bot, "_download_slack_image_files",
                        lambda *a, **k: [])

    event = _empty_event(channel_type="im", channel="DABCDEF")
    bot._process(event, client)

    # The door must have been crossed with the placeholder text exactly once.
    calls = [c.kwargs for c in say.call_args_list]
    placeholder_calls = [
        c for c in calls
        if c.get("text") == "(empty message — send some text and I'll work on it)"
    ]
    assert len(placeholder_calls) == 1, (
        f"DM with empty text must post the placeholder once; got "
        f"calls={calls}"
    )


@pytest.mark.parametrize("channel_type", ["channel", "private_channel", "mpim", "group"])
def test_empty_message_in_shared_channel_silent(import_bot, monkeypatch, channel_type):
    """Shared channels: placeholder is SUPPRESSED. Nothing crosses the door."""
    bot = import_bot
    say = _patch_door(bot, monkeypatch)
    client = MagicMock()
    monkeypatch.setattr(bot, "_extract_text_from_event", lambda e: "")
    monkeypatch.setattr(bot, "_strip_mentions", lambda t: t)
    # _download_slack_image_files returns list[str] (no images here).
    monkeypatch.setattr(bot, "_download_slack_image_files",
                        lambda *a, **k: [])

    event = _empty_event(channel_type=channel_type, channel="C0SHARED")
    bot._process(event, client)

    # No post for the placeholder.
    calls = [c.kwargs for c in say.call_args_list]
    placeholder_calls = [
        c for c in calls
        if c.get("text") == "(empty message — send some text and I'll work on it)"
    ]
    assert placeholder_calls == [], (
        f"Shared channel (type={channel_type}) with empty text MUST be "
        f"silent — the placeholder pollutes the channel in front of the "
        f"team. Calls: {calls}"
    )
