"""Blank / unresolved person on the file-level credential paths.

``connections.token_path / flag_path / list_accounts`` answer the PRIMARY's
flat file for None or "" (that is the helper contract: ``credentials_for``
decides the grant). These tests pin (1) that contract, so nobody mistakes it
for a safe default, and (2) that every caller which OPENS or OVERWRITES that
file on someone's behalf refuses a blank person instead.

All state is tmp-scoped; fake token files only; no network.
"""
from __future__ import annotations

import json
import sqlite3

import pytest

OWNER = "owner@example.com"
MEMBER = "member@example.com"
BLANKS = [None, "", "   "]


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
              "NEO_REQUESTER", "ECHO_REQUESTER"):
        monkeypatch.delenv(v, raising=False)
    from neo.core import connections
    connections._hidden_memo.clear()
    c = sqlite3.connect(str(db))
    c.execute("CREATE TABLE users (email TEXT PRIMARY KEY, role TEXT)")
    c.execute("CREATE TABLE connection_sharing (slug TEXT PRIMARY KEY, policy TEXT)")
    c.execute("INSERT INTO users VALUES (?, 'owner')", (OWNER,))
    c.execute("INSERT INTO users VALUES (?, 'member')", (MEMBER,))
    c.commit()
    c.close()
    return creds


def _primary_file(creds, slug="github"):
    from neo.core import connections
    p = creds / connections._legacy_filename(slug)
    p.write_text(json.dumps({"access_token": "PRIMARY-FAKE"}))
    return p


# ---- (1) the helper contract, pinned ---------------------------------------

@pytest.mark.parametrize("who", [None, ""])
def test_helpers_answer_the_primarys_file_for_blank(env, who):
    from neo.core import connections
    f = _primary_file(env)
    assert connections.token_path(who, "github") == f
    assert connections.flag_path(who, "github") == connections.flag_path(
        connections.AUTOMATION_PRINCIPAL(), "github")


def test_require_person_denies_blank_and_unverified(env):
    from neo.core import connections
    for who in BLANKS + ["unverified:Ben"]:
        with pytest.raises(connections.CredentialDenied):
            connections.require_person(who)
    assert connections.require_person(f" {MEMBER} ") == MEMBER


def test_require_person_failopen_switch(env, monkeypatch):
    monkeypatch.setenv("ECHO_PRINCIPAL_FAILOPEN", "1")
    from neo.core import connections
    assert connections.require_person(None) == ""


# ---- (2) callers that read / overwrite ---------------------------------------

@pytest.mark.parametrize("who", BLANKS)
def test_is_connected_false_for_blank_viewer(env, who):
    from neo.domain import app_actions
    _primary_file(env)
    assert app_actions.is_connected(OWNER, "github") is True
    assert app_actions.is_connected(who, "github") is False


@pytest.mark.parametrize("who", BLANKS)
def test_app_auth_persist_refuses_blank_and_keeps_primary_file(env, who):
    from neo.core import connections
    from neo.domain import app_auth
    f = _primary_file(env)
    before = f.read_text()
    with pytest.raises(connections.CredentialDenied):
        app_auth.persist("github", {"access_token": "ATTACKER"}, who)
    assert f.read_text() == before


def test_app_auth_persist_named_person_still_works(env):
    from neo.domain import app_auth
    out = app_auth.persist("github", {"access_token": "M"}, MEMBER)
    assert json.loads(out.read_text())["access_token"] == "M"


@pytest.mark.parametrize("mod, where", [
    ("notion", "neo.web.routes.notion"),
    ("salesforce", "neo.domain.app_plugins.salesforce.connect"),
])
@pytest.mark.parametrize("who", BLANKS)
def test_oauth_persist_token_refuses_blank(env, mod, where, who):
    import importlib
    from neo.core import connections
    m = importlib.import_module(where)
    f = _primary_file(env, mod)
    before = f.read_text()
    with pytest.raises(connections.CredentialDenied):
        m._persist_token({"access_token": "ATTACKER"}, who)
    assert f.read_text() == before


# ---- (3) social_browser ------------------------------------------------------

def test_social_load_denies_unnamed_and_allows_named(env, monkeypatch):
    from neo.core import connections
    from neo.domain import social_browser as sb
    monkeypatch.setattr(sb, "_creds_dir", lambda: env, raising=False)
    plat = sorted(sb.PLATFORMS)[0]
    for who in BLANKS:
        with pytest.raises(sb.SocialBrowserDisabled, match="no person named"):
            sb.SocialBrowserConfig.load(plat, user=who)
    # a named person gets past the unnamed gate (then a normal not-provisioned miss)
    with pytest.raises(sb.SocialBrowserDisabled) as e:
        sb.SocialBrowserConfig.load(plat, user=connections.AUTOMATION_PRINCIPAL())
    assert "no person named" not in str(e.value)


def test_social_load_uses_turn_principal(env, monkeypatch):
    from neo.domain import social_browser as sb
    monkeypatch.setenv("NEO_REQUESTER", MEMBER)
    plat = sorted(sb.PLATFORMS)[0]
    with pytest.raises(sb.SocialBrowserDisabled) as e:
        sb.SocialBrowserConfig.load(plat)
    assert "no person named" not in str(e.value)


def test_social_is_provisioned_still_answers(env):
    from neo.domain import social_browser as sb
    assert sb.is_provisioned(sorted(sb.PLATFORMS)[0]) is False
    assert set(sb.provision_status()) == set(sb.PLATFORMS)


def test_validate_session_passes_user_through(env, monkeypatch):
    from neo.domain import social_browser as sb
    seen = {}

    def fake_load(platform, user=None, account=None):
        seen["user"] = user
        raise sb.SocialBrowserDisabled("stop")
    monkeypatch.setattr(sb.SocialBrowserConfig, "load", staticmethod(fake_load))
    plat = sorted(sb.PLATFORMS)[0]
    sb.validate_session(plat, user=MEMBER)
    assert seen["user"] == MEMBER
    sb.validate_session(plat)
    assert seen["user"] == OWNER      # org default is NAMED, never None


def test_social_delete_without_sender_refuses_and_never_deletes(env, monkeypatch):
    from neo.domain import draft_send, social_browser as sb
    plat = sorted(sb.PLATFORMS)[0]
    monkeypatch.setattr(sb, "draft_delete", lambda *a, **k: object())
    with pytest.raises(draft_send.DraftSendError):
        draft_send._send_social_delete(
            {"platform": plat, "post_url": "https://example.com/p/1"})


@pytest.mark.parametrize("policy", [None, "personal", "approve"])
def test_taking_a_post_down_never_borrows_the_primarys_captured_session(env, monkeypatch, policy):
    """A session captured on the server is the primary's own. A member with no
    session and no computer of their own is refused before any browser starts,
    unless the connection was shared with them."""
    from neo.domain import draft_send, social_browser as sb
    plat = sorted(sb.PLATFORMS)[0]
    sb._flag_file(plat).touch()
    sb._session_file(plat).write_text("{}")
    if policy:
        c = sqlite3.connect(str(env.parent / "state.db"))
        c.execute("INSERT INTO connection_sharing VALUES (?, ?)", (plat, policy))
        c.commit()
        c.close()
    assert sb.SocialBrowserConfig.load(plat, user=OWNER).session_file   # it is there to be taken
    started = []
    monkeypatch.setattr(sb, "draft_delete", lambda *a, **k: object())
    monkeypatch.setattr(sb.SocialBrowserClient, "__enter__",
                        lambda self: started.append(self.cfg) or self)
    monkeypatch.setattr(sb.SocialBrowserClient, "commit_delete",
                        lambda self, d, confirm=False: {"status": "deleted"})
    card = {"platform": plat, "post_url": "https://example.com/p/1"}
    for who in (MEMBER, "stranger@example.com", "", None):
        with pytest.raises(draft_send.DraftSendError):
            draft_send._send_social_delete({**card, "_sender_email": who})
    assert started == []


# ---- (4) named org jobs still work -------------------------------------------

def test_usage_report_org_integrations_is_slug_only_flag_listing(env):
    """reg.INTEGRATIONS does not exist, so _org_integrations has only ever
    used its flag-glob fallback: slugs from *_enabled.flag, no token read and
    no per-person path helper. Pinned so a future status_for rewrite names the
    org principal explicitly."""
    from neo.domain import usage_report
    (env / "github_enabled.flag").touch()
    assert "github" in usage_report._org_integrations()


# ---- (5) shipping risk: system jobs that pass no requester --------------------

@pytest.mark.parametrize("slug", ["clickup", "metabase"])
def test_timer_job_with_no_requester_still_gets_the_org_file(env, slug):
    """clickup_sweep / echo_aggregator / metabase callers reach credentials via
    resolve_token_file(user=None). It names the org principal itself, so the
    fail-closed flip does not strand them."""
    import sqlite3 as _s
    from neo.core import connections
    c = _s.connect(str(env.parent / "state.db"))
    c.execute("INSERT INTO connection_sharing VALUES (?, 'org')", (slug,))
    c.commit(); c.close()
    f = env / connections._legacy_filename(slug)
    f.write_text(json.dumps({"api_key": "ORG-FAKE"}))
    connections._hidden_memo.clear()
    got = connections.resolve_token_file(slug, user=None, default=None)
    assert got == f


def test_slack_user_token_search_with_no_requester_is_empty_not_primary(env):
    (env / "slack_enabled.flag").touch()
    (env / "slack_user_token.json").write_text(json.dumps({"access_token": "xoxp-FAKE"}))
    from neo.channels.slack import slack_api
    assert slack_api._user_token(None) is None
    assert slack_api._user_token("") is None
