"""Layer 2 — Neo ↔ real Slack Web API.

Posts a unique marker message to a real TEST channel via the real
``chat.postMessage`` endpoint, then reads it back via the real
``conversations.history`` endpoint and confirms the round-trip.

This catches the class of failure a mock can't: an expired/rotated
bot token, a channel the bot was kicked from, a Slack API contract
change, or a scope the app no longer holds.

Guardrails
==========
- Posts ONLY to ``TEST_SLACK_CHANNEL`` (never Alex's DM). The test
  refuses to run if that env var resolves to a DM id (starts with "D")
  so a misconfiguration can't spam Alex — see
  bugs/test-framework-production-grade.md "TEST_SLACK_CHANNEL must be a
  real channel, NOT Alex's DM".
- Skips entirely when no real bot token / test channel is configured.
"""
from __future__ import annotations

import time
import uuid

import pytest

from . import _util


def _client():
    token = _util.require("SLACK_BOT_TOKEN")
    slack_sdk = pytest.importorskip("slack_sdk")
    return slack_sdk.WebClient(token=token)


def _test_channel() -> str:
    channel = _util.real_value("TEST_SLACK_CHANNEL")
    if not channel:
        pytest.skip("TEST_SLACK_CHANNEL not set; skipping live Slack round-trip")
    if channel.startswith("D"):
        pytest.fail(
            f"TEST_SLACK_CHANNEL={channel!r} looks like a DM id; live tests "
            "must post to a dedicated test channel, never a DM (would spam Alex)"
        )
    return channel


def test_post_and_read_back_round_trips():
    client = _client()
    channel = _test_channel()

    marker = f"phase3-real-slack {uuid.uuid4().hex}"
    post = client.chat_postMessage(
        channel=channel, text=marker, unfurl_links=False, unfurl_media=False,
    )
    assert post.get("ok") is True, f"chat.postMessage not ok: {post.data!r}"
    posted_ts = post["ts"]

    # Read back via the real history endpoint. The message is the most
    # recent post; a small oldest= window keeps the payload tiny.
    history = client.conversations_history(
        channel=channel, oldest=posted_ts, inclusive=True, limit=5,
    )
    assert history.get("ok") is True, f"conversations.history not ok: {history.data!r}"
    texts = [m.get("text", "") for m in history.get("messages", [])]
    assert any(marker in t for t in texts), (
        f"posted marker not found when reading back channel {channel}; "
        f"got {texts!r}"
    )
    _util.assert_no_anti_patterns(" ".join(texts), context="slack history")


def test_auth_test_identifies_the_bot():
    """auth.test against the real API proves the token is live and tells us
    which workspace/bot we're acting as — the cheapest possible canary for
    a rotated or revoked token."""
    client = _client()
    resp = client.auth_test()
    assert resp.get("ok") is True, f"auth.test failed: {resp.data!r}"
    assert resp.get("user_id"), "auth.test returned no bot user_id"
    assert resp.get("team_id"), "auth.test returned no team_id"
