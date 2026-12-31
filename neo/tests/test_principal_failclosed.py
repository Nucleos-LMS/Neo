"""Phase I-1: an unresolved or unknown requester gets NOTHING.

Avery's rule: a sender only ever gets what their own Neo account gives them.
Before this change ``credentials_for(None | "", app)`` resolved to the PRIMARY
user's credential, and an unknown person ("unverified:x", a stranger's email,
a bare Slack id) canonicalised to *themselves* and fell through to the ORG leg,
so under sharing policy "org" they were handed the org token.

All state is tmp-scoped; no network, no real credential.
"""
from __future__ import annotations

import json
import logging
import sqlite3

import pytest

OWNER = "owner@example.com"
MEMBER = "member@example.com"
STRANGER = "stranger@evil.example"
UNKNOWN = [None, "", "   ", "unverified:Ben Display", "unverified:x", STRANGER,
           "U0STRANGER", "not-an-email"]


@pytest.fixture
def env(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    db = tmp_path / "state.db"
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.setenv("NEO_PRIMARY_USER", OWNER)
    monkeypatch.setenv("NEO_PRINCIPAL_TELEMETRY", "0")
    for v in ("NEO_PRINCIPAL_FAILOPEN", "ECHO_PRINCIPAL_FAILOPEN",
              "NEO_REQUESTER", "ECHO_REQUESTER", "SLACK_USER_TOKEN"):
        monkeypatch.delenv(v, raising=False)
    from neo.core import connections
    connections._hidden_memo.clear()
    c = sqlite3.connect(str(db))
    c.execute("CREATE TABLE users (email TEXT PRIMARY KEY, role TEXT)")
    c.execute("CREATE TABLE connection_sharing (slug TEXT PRIMARY KEY, policy TEXT)")
    c.execute("INSERT INTO users VALUES (?, 'owner')", (OWNER,))
    c.execute("INSERT INTO users VALUES (?, 'member')", (MEMBER,))
    for slug in ("github", "clickup"):
        c.execute("INSERT INTO connection_sharing VALUES (?, 'org')", (slug,))
    c.commit()
    c.close()
    for slug in ("github", "clickup"):
        fname = connections._legacy_filename(slug)
        (creds / fname).write_text(json.dumps({"access_token": "ORG-" + slug}))
    return creds, db


@pytest.mark.parametrize("who", UNKNOWN)
@pytest.mark.parametrize("app", ["github", "clickup"])
def test_unknown_requester_gets_no_org_credential(env, who, app):
    from neo.core import connections
    g = connections.credentials_for(who, app)
    assert g.source == "none"
    assert g.token_path is None
    assert not g.available
    assert g.requires_approval is False
    assert g.deny_reason, "a denial must say why, in plain words"


@pytest.mark.parametrize("who", [None, "", "unverified:x"])
def test_unresolved_requester_gets_no_personal_credential(env, who):
    creds, _ = env
    from neo.core import connections
    (creds / "slack_enabled.flag").touch()
    g = connections.credentials_for(who, "slack")
    assert g.source == "none" and g.token_path is None and g.deny_reason


def test_deny_reason_is_plain_not_internal(env):
    from neo.core import connections
    r = connections.credentials_for(None, "github").deny_reason
    assert "identity" in r.lower() and "primary" in r.lower()
    assert "Traceback" not in r


def test_unknown_gets_nothing_even_if_policy_is_org_and_primary_connected(env):
    """The exact leak: a stranger under policy=org used to receive the org token."""
    from neo.core import connections
    assert connections.credentials_for(OWNER, "github").source == "org"
    assert connections.credentials_for(STRANGER, "github").token_path is None


def test_owner_and_member_still_work(env):
    creds, _ = env
    from neo.core import connections
    assert connections.credentials_for(OWNER, "github").available
    g = connections.credentials_for(MEMBER, "github")      # policy org, a member
    assert g.source == "org" and g.available
    mine = creds / "users" / MEMBER
    mine.mkdir(parents=True)
    fname = connections._legacy_filename("clickup")
    (mine / fname).write_text('{"api_key":"pk_mine"}')
    g = connections.credentials_for(MEMBER, "clickup")
    assert g.source == "own" and g.token_path == mine / fname


def test_member_alias_still_resolves(env):
    from neo.core import connections
    connections.register_identity(MEMBER, aliases=["adm-member@example.com"])
    assert connections.credentials_for("adm-member@example.com", "github").available


def test_slack_uid_in_identity_registry_still_resolves(env):
    from neo.core import connections
    connections.register_identity(MEMBER, slack_uid="U0MEMBER")
    assert connections.credentials_for("U0MEMBER", "github").available


def test_is_primary_none_is_false(env):
    from neo.core import connections
    assert connections.is_primary(None) is False
    assert connections.is_primary("") is False
    assert connections.is_primary(OWNER) is True
    assert connections.is_primary(MEMBER) is False


def test_shared_session_denial_refuses_unresolved_and_unknown(env):
    from neo.core import connections
    assert connections.shared_session_denial(None, "github")
    assert connections.shared_session_denial("unverified:x", "github")
    assert connections.shared_session_denial(STRANGER, "github")
    assert connections.shared_session_denial(OWNER, "github") is None


def test_own_token_path_unknown_is_none(env):
    from neo.core import connections
    for who in UNKNOWN:
        assert connections.own_token_path(who, "github", "clickup") is None


# --- the rollback switch --------------------------------------------------

@pytest.mark.parametrize("name", ["NEO_PRINCIPAL_FAILOPEN", "ECHO_PRINCIPAL_FAILOPEN"])
def test_failopen_switch_restores_legacy_loudly(env, monkeypatch, caplog, name):
    from neo.core import connections
    monkeypatch.setenv(name, "1")
    with caplog.at_level(logging.WARNING):
        g = connections.credentials_for(None, "github")
    assert g.source == "org" and g.available            # the old behaviour
    assert any("FAILOPEN" in r.getMessage().upper() for r in caplog.records)


def test_failopen_default_is_closed(env):
    from neo.core import connections
    assert connections.failopen_enabled() is False
    assert connections.credentials_for(None, "github").token_path is None


# --- system jobs keep working because they NAME themselves --------------------

def test_automation_principal_is_explicit_and_gets_the_org_credential(env):
    from neo.core import connections
    assert connections.AUTOMATION_PRINCIPAL() == OWNER
    g = connections.credentials_for(connections.AUTOMATION_PRINCIPAL(), "github")
    assert g.source == "org" and g.available


def test_mail_for_org_still_gets_its_mailbox(env, monkeypatch):
    """mail.for_org used to pass None; it now names the automation principal."""
    from neo.domain import mail
    creds, _ = env
    from neo.core import connections
    fname = connections._legacy_filename("github")
    monkeypatch.setattr(mail, "_declared_providers",
                        lambda: [("github", "microsoft_graph")])
    seen = {}
    real = connections.credentials_for

    def spy(person, slug, **kw):
        seen["person"] = person
        return real(person, slug, **kw)
    monkeypatch.setattr(connections, "credentials_for", spy)
    acct = mail.for_org("github")
    assert acct.slug == "github"
    assert seen["person"] == connections.AUTOMATION_PRINCIPAL()
    assert str(acct._token_path).endswith(fname)


def test_wrapper_without_requester_is_automation_and_keeps_its_token(env):
    """A timer calling a wrapper with no requester declared = the org's job."""
    creds, _ = env
    from neo.core import connections
    p = connections.resolve_token_file("github", user=None)
    assert p is not None and p.name == connections._legacy_filename("github")


@pytest.mark.parametrize("who", ["unverified:x", STRANGER, "U0STRANGER"])
def test_wrapper_for_a_named_unknown_person_is_denied(env, who):
    from neo.core import connections
    with pytest.raises(connections.CredentialDenied):
        connections.resolve_token_file("github", user=who)


def test_wrapper_env_requester_unknown_is_denied(env, monkeypatch):
    from neo.core import connections
    monkeypatch.setenv("NEO_REQUESTER", "unverified:x")
    with pytest.raises(connections.CredentialDenied):
        connections.resolve_token_file("github")


def test_wrapper_member_gets_org_token_under_org_policy(env):
    from neo.core import connections
    assert connections.resolve_token_file("github", user=MEMBER) is not None


# --- Slack surfaces ------------------------------------------------------------

@pytest.mark.parametrize("who", [None, "", "unverified:x", STRANGER, "U0STRANGER"])
def test_slack_api_unknown_sender_has_no_token(env, who):
    creds, _ = env
    from neo.channels.slack import slack_api
    from neo.core import connections
    d = creds / "users" / OWNER
    d.mkdir(parents=True)
    (d / "slack_user_token.json").write_text(json.dumps(
        {"user_token": "xoxp-owner", "user_scope": "chat:write"}))
    (d / "slack_enabled.flag").touch()
    (creds / "slack_enabled.flag").touch()
    assert slack_api._user_token(who) is None
    assert slack_api.has_user_token(who) is False
    assert slack_api.can_send_as_user(who) is False


def test_slack_api_owner_and_member_keep_their_own_token(env):
    creds, _ = env
    from neo.channels.slack import slack_api
    for who in (OWNER, MEMBER):
        d = creds / "users" / who
        d.mkdir(parents=True)
        (d / "slack_user_token.json").write_text(json.dumps(
            {"user_token": "xoxp-" + who, "user_scope": "chat:write"}))
        (d / "slack_enabled.flag").touch()
        assert slack_api._user_token(who) == "xoxp-" + who


# --- app credential accessor -----------------------------------------------------

@pytest.mark.parametrize("who", [None, "", "unverified:x", STRANGER])
def test_app_credentials_unknown_requester_gets_nothing(env, who):
    from neo.domain import app_credentials as ac
    assert ac.user_token_path("github", who) is None
    assert ac.user_token_data("github", who) is None
