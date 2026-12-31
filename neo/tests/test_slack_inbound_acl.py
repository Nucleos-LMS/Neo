"""Empty ALLOWED_USER_IDS must not silence the org's Slack owners.

With an empty allow-list the default is deny-all, which would make on_message
drop every DM before the dedup ledger. Owners stay allowed; strangers stay denied.
"""
from __future__ import annotations

import time

import pytest

from neo.channels.slack import bot

OWNER = "UOWNER001"
STRANGER = "USTRANGER1"


@pytest.fixture(autouse=True)
def _acl(monkeypatch):
    monkeypatch.setattr(bot, "ALLOWED_USERS", set())
    monkeypatch.setattr(bot, "SLACK_ALLOW_ALL", False)
    monkeypatch.setattr(bot, "OWNER_USER_IDS", {OWNER})
    monkeypatch.setattr(bot, "_INBOUND_HEALTH", {"denied": 0, "handled": 0,
                        "last_denied_at": 0.0, "last_handled_at": 0.0}, raising=False)


def _dm(user):
    return {"type": "message", "user": user, "channel": "D1", "channel_type": "im",
            "text": "hi", "ts": "1.1", "event_ts": "1.1"}


def _run(monkeypatch, user):
    calls = []
    monkeypatch.setattr(bot, "_process", lambda e, c: calls.append(e["user"]))
    monkeypatch.setattr(bot, "_try_claim_event", lambda e, ingest_path="": True)
    monkeypatch.setattr(bot, "_stamp_event_received", lambda *a, **k: None)
    bot.on_message(_dm(user), object(), lambda *a, **k: None)
    time.sleep(0.2)
    return calls


def test_owner_dm_is_handled_with_empty_allowlist(monkeypatch):
    assert _run(monkeypatch, OWNER) == [OWNER]


def test_stranger_still_denied_with_empty_allowlist(monkeypatch):
    assert _run(monkeypatch, STRANGER) == []


def test_both_apps_share_the_listener_so_both_are_fixed():
    kinds = {fn.__name__ for _k, _a, _kw, fn in bot._LISTENERS}
    assert "on_message" in kinds  # build_app_for registers these on echo AND neo


def test_health_is_honest_when_everything_is_denied(monkeypatch):
    assert _run(monkeypatch, STRANGER) == []
    h = bot.inbound_health()
    assert h["denied"] == 1 and h["handled"] == 0 and h["ok"] is False


def test_health_ok_once_a_message_is_handled(monkeypatch):
    _run(monkeypatch, STRANGER)
    time.sleep(0.01)
    _run(monkeypatch, OWNER)
    assert bot.inbound_health()["ok"] is True


def test_a_role_taken_away_counts_at_once(monkeypatch):
    from neo.channels.slack import bot
    admins = {"alex@example.com"}
    monkeypatch.setattr(bot, "OWNER_USER_IDS", set())
    monkeypatch.setattr(bot, "_slack_email", lambda uid: "alex@example.com")
    monkeypatch.setattr(bot._org_people, "is_super_admin_email", lambda e, **k: e in admins)
    assert bot._is_data_owner("U0ROLETEST") is True
    admins.clear()
    assert bot._is_data_owner("U0ROLETEST") is False


def test_the_pollers_keep_their_place_in_neos_own_folder():
    from neo.channels.slack import bot
    for f in (bot._DM_POLL_STATE_FILE, bot._APP_MENTION_POLL_STATE_FILE, bot._REACTION_POLL_STATE_FILE):
        assert f == str(bot.paths.data_path(f.rsplit("/", 1)[1]))
