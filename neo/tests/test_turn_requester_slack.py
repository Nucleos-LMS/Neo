"""A turn's own requester reaches the per-person app wrappers (Slack search).

The live fail-open inventory showed ``slack_api.search_messages(q)`` reaching
``app_credentials.user_token`` with NO person while the turn's NEO_REQUESTER was
set: the model's bash snippets call it without an argument, and ClickUp & co.
pick the requester up through ``connections.resolve_token_file`` but the generic
per-person accessor did not. Under the fail-closed rule that meant "connect
Slack" for everyone, in every turn. The accessor now reads the turn's declared
requester, and ONLY that: outside a turn nobody is named, nobody is served.
"""
from __future__ import annotations

import json
import sqlite3

import pytest

OWNER, MEMBER = "ada@zephyr.example", "ben@zephyr.example"


@pytest.fixture()
def world(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    db = tmp_path / "t.db"
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.setenv("ECHO_PRIMARY_USER", OWNER)
    monkeypatch.delenv("SLACK_USER_TOKEN", raising=False)
    for k in ("NEO_REQUESTER", "ECHO_REQUESTER", "NEO_TURN_TOKEN",
              "NEO_PRINCIPAL_FAILOPEN", "ECHO_PRINCIPAL_FAILOPEN"):
        monkeypatch.delenv(k, raising=False)
    from neo.core.storage import Store
    Store(db)
    con = sqlite3.connect(db)
    for e, role, prim in ((OWNER, "owner", 1), (MEMBER, "member", 0)):
        con.execute("INSERT OR IGNORE INTO users (id,email,name,role,is_primary,created_at)"
                    " VALUES (?,?,?,?,?,1)", (e, e, e.split("@")[0], role, prim))
    con.commit(); con.close()
    for who, tok in ((OWNER, "xoxp-OWNER"), (MEMBER, "xoxp-MEMBER")):
        d = creds / "users" / who
        d.mkdir(parents=True)
        (d / "slack_user_token.json").write_text(json.dumps(
            {"access_token": tok, "scope": "search:read,chat:write"}))
        (d / "slack_enabled.flag").write_text("1")
    return None


def test_a_member_turn_with_no_argument_gets_the_members_own_token(world, monkeypatch):
    from neo.channels.slack import slack_api
    monkeypatch.setenv("NEO_REQUESTER", MEMBER)
    assert slack_api._user_token() == "xoxp-MEMBER"
    assert slack_api.has_user_token() is True
    assert "chat:write" in slack_api._user_scopes()


def test_an_owner_turn_gets_the_owners_own_token(world, monkeypatch):
    from neo.channels.slack import slack_api
    monkeypatch.setenv("NEO_REQUESTER", OWNER)
    assert slack_api._user_token() == "xoxp-OWNER"


def test_an_explicit_requester_beats_the_turns(world, monkeypatch):
    from neo.channels.slack import slack_api
    monkeypatch.setenv("NEO_REQUESTER", OWNER)
    assert slack_api._user_token(MEMBER) == "xoxp-MEMBER"


def test_outside_a_turn_nobody_is_named_so_nobody_is_served(world):
    from neo.channels.slack import slack_api
    assert slack_api._user_token() is None
    assert slack_api.has_user_token() is False
    assert slack_api._user_scopes() == set()


def test_a_member_without_a_token_never_gets_the_owners(world, monkeypatch, tmp_path):
    from neo.channels.slack import slack_api
    (tmp_path / "creds" / "users" / MEMBER / "slack_user_token.json").unlink()
    monkeypatch.setenv("NEO_REQUESTER", MEMBER)
    assert slack_api._user_token() is None
