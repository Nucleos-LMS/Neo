"""Tests for draft_send._send_slack as-user routing.

A Slack draft card can carry ``send_as`` = user/me, which routes the send
through Alex's own Slack USER token (posts as HIM) instead of the Neo bot
token. Default (no send_as) still posts as Neo. The user path is gated on
``can_send_as_user()`` so a send that Slack would bounce for a missing scope
fails loudly with a clear message instead of silently posting as the bot.
"""
import sys
from pathlib import Path

import pytest


from neo.domain import draft_send  # noqa: E402
from neo.channels.slack import slack_api  # noqa: E402


@pytest.fixture
def capture_send(monkeypatch):
    """Capture send_dm calls and stub the resolver helpers."""
    calls = {}

    def fake_send_dm(target, body, *, as_user=False, requester=None):
        calls["send_dm"] = {"target": target, "body": body,
                             "as_user": as_user, "requester": requester}

    monkeypatch.setattr(slack_api, "send_dm", fake_send_dm)
    monkeypatch.setattr(slack_api, "resolve_mentions_in_text", lambda b: b)
    return calls


def test_default_sends_as_echobot(capture_send, monkeypatch):
    # Even if the user token could send, absence of send_as = Neo.
    monkeypatch.setattr(slack_api, "can_send_as_user", lambda requester=None: True)
    draft_send._send_slack({"type": "slack", "to": "Jordan Example", "body": "hi"})
    assert capture_send["send_dm"]["as_user"] is False


def test_send_as_user_routes_through_user_token(capture_send, monkeypatch):
    monkeypatch.setattr(slack_api, "can_send_as_user", lambda requester=None: True)
    monkeypatch.setattr(
        slack_api,
        "user_token_identity",
        lambda requester=None: {"user_id": "U1", "name": "alex", "email": "alex@example.com"},
    )
    draft_send._send_slack(
        {
            "type": "slack",
            "to": "Jordan Example",
            "body": "hi",
            "send_as": "user",
            "_sender_email": "alex@example.com",
        }
    )
    assert capture_send["send_dm"]["as_user"] is True
    assert capture_send["send_dm"]["target"] == "Jordan Example"


def test_send_as_user_refused_when_token_belongs_to_someone_else(monkeypatch):
    # The shared user-token slot can be overwritten by another person's
    # /integrations connect, so "send as me" must check whose token it is.
    monkeypatch.setattr(slack_api, "can_send_as_user", lambda requester=None: True)
    monkeypatch.setattr(slack_api, "resolve_mentions_in_text", lambda b: b)
    monkeypatch.setattr(
        slack_api,
        "user_token_identity",
        lambda requester=None: {"user_id": "U2", "name": "kai", "email": "kai.sample@example.com"},
    )
    with pytest.raises(draft_send.DraftSendError) as exc:
        draft_send._send_slack(
            {
                "type": "slack",
                "to": "Harper",
                "body": "hi",
                "send_as": "user",
                "_sender_email": "alex@example.com",
            }
        )
    assert "isn't yours" in str(exc.value)
    assert "kai.sample@example.com" in str(exc.value)


def test_send_as_user_blocked_without_scope(monkeypatch):
    monkeypatch.setattr(slack_api, "can_send_as_user", lambda requester=None: False)
    monkeypatch.setattr(slack_api, "resolve_mentions_in_text", lambda b: b)
    with pytest.raises(draft_send.DraftSendError) as exc:
        draft_send._send_slack(
            {"type": "slack", "to": "Jordan Example", "body": "hi", "send_as": "me"}
        )
    assert "chat:write" in str(exc.value)
