"""Tests for neo/channels/slack/slack_api.py — the OWNED Slack send wrapper that
bypasses the flaky claude.ai Slack MCP.

All Slack HTTP is mocked via a fake WebClient injected at module._client;
no real SLACK_BOT_TOKEN or network needed. Covers:
  - the module imports + exposes send_dm / resolve_user / post_message
  - import is network-safe (no token read at import time)
  - resolve_user prefers email lookup, falls back to a name scan
  - send_dm resolves → opens a DM → posts, and raises clearly when the
    person can't be resolved
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest


from neo.channels.slack import slack_api  # noqa: E402


def test_module_exposes_public_api():
    for name in ("send_dm", "resolve_user", "post_message", "open_dm"):
        assert hasattr(slack_api, name), f"slack_api missing {name}"
        assert callable(getattr(slack_api, name))


def test_import_is_network_safe(monkeypatch):
    # Importing must not require the token; _client() only reads it lazily.
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    import importlib
    importlib.reload(slack_api)  # must not raise even with no token set
    with pytest.raises(RuntimeError):
        slack_api._client()


class _FakeClient:
    def __init__(self, *, members=None, lookup=None):
        self._members = members or []
        self._lookup = lookup or {}
        self.posted = []

    def users_lookupByEmail(self, email):
        if email in self._lookup:
            return {"user": {"id": self._lookup[email]}}
        raise RuntimeError("users_not_found")

    def users_list(self, limit=200, cursor=None):
        return {"members": self._members, "response_metadata": {"next_cursor": ""}}

    def conversations_open(self, users):
        return {"channel": {"id": f"D-{users[0]}"}}

    def chat_postMessage(self, channel, text):
        self.posted.append((channel, text))
        return {"ok": True, "channel": channel, "ts": "1.0"}


def _patch_client(monkeypatch, fake):
    monkeypatch.setattr(slack_api, "_client", lambda: fake)


def test_resolve_user_by_email(monkeypatch):
    fake = _FakeClient(lookup={"v@example.com": "U_EMAIL"})
    _patch_client(monkeypatch, fake)
    assert slack_api.resolve_user("v@example.com") == "U_EMAIL"


def test_resolve_user_by_name_scan(monkeypatch):
    fake = _FakeClient(members=[
        {"id": "U1", "real_name": "Drew Example", "profile": {}},
        {"id": "U2", "real_name": "Someone Else", "profile": {}},
    ])
    _patch_client(monkeypatch, fake)
    assert slack_api.resolve_user("drew example") == "U1"  # case-insensitive
    assert slack_api.resolve_user("nobody here") is None


@pytest.mark.allow_send
def test_send_dm_happy_path(monkeypatch):
    monkeypatch.setenv("VULCAN_ENV", "prod")  # env_guard: sends allowed on prod only
    fake = _FakeClient(members=[
        {"id": "U1", "real_name": "Drew Example", "profile": {}},
    ])
    _patch_client(monkeypatch, fake)
    slack_api.send_dm("Drew Example", "hello")
    assert fake.posted == [("D-U1", "hello")]


@pytest.mark.allow_send
def test_send_dm_unresolvable_raises(monkeypatch):
    monkeypatch.setenv("VULCAN_ENV", "prod")  # env_guard: sends allowed on prod only
    fake = _FakeClient(members=[])
    _patch_client(monkeypatch, fake)
    with pytest.raises(ValueError):
        slack_api.send_dm("Ghost Person", "hi")


@pytest.mark.allow_send
def test_send_dm_as_user_routes_through_user_client(monkeypatch):
    monkeypatch.setenv("VULCAN_ENV", "prod")  # env_guard: mocked transmit
    # Resolution + user lookup happen on the bot client; the actual send (and
    # the DM open) must go through the USER client so it posts AS Alex.
    bot = _FakeClient(members=[
        {"id": "U1", "real_name": "Jordan Example", "profile": {}},
    ])
    user = _FakeClient()
    _patch_client(monkeypatch, bot)
    monkeypatch.setattr(slack_api, "_user_client", lambda requester=None: user)
    slack_api.send_dm("Jordan Example", "hey", as_user=True)
    assert user.posted == [("D-U1", "hey")]  # sent as Alex
    assert bot.posted == []                   # not as Neo


def test_can_send_as_user_needs_chat_write(monkeypatch):
    monkeypatch.setattr(slack_api, "has_user_token", lambda requester=None: True)
    # read-only grant → cannot send as user
    monkeypatch.setattr(slack_api, "_user_scopes", lambda requester=None: {"im:history", "search:read"})
    assert slack_api.can_send_as_user() is False
    # once chat:write is granted → can send as user
    monkeypatch.setattr(slack_api, "_user_scopes", lambda requester=None: {"chat:write", "im:history"})
    assert slack_api.can_send_as_user() is True
    # no token at all → False even if scopes somehow present
    monkeypatch.setattr(slack_api, "has_user_token", lambda requester=None: False)
    assert slack_api.can_send_as_user() is False
