"""Identity/gating model tests: the credential choke point.

Pins the Rule-2 invariants:
  * FORGERY REGRESSION — requester X with no credential of their own NEVER
    gets Y's token (personal mode), for Slack sends specifically: the send
    path raises the connect-your-own error and nothing is posted.
  * VAULT ISOLATION — a grant for X never resolves inside users/<Y>/.
  * READ-NEVER — the legacy flat slack_user_token.json is never read, even
    for the primary user (per_user_only + the _forbid_flat_path belt).
  * ORG ATTRIBUTION — an org-mode grant writes a connection_use_log row.
  * GUEST DENIAL — org-mode credentials are denied to role=guest outright.
  * SCAFFOLDER/REGISTRY — identity_mode is REQUIRED everywhere.

All state is tmp-scoped (NEO_CREDS_DIR + NEO_STATE_DB);
no network, no real credentials, no outbound sends.
"""
from __future__ import annotations

import importlib
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ALEX = "alex@example.com"
BLAIR = "blair@example.com"
PARKER = "parker@example.com"
GUEST = "guest@example.com"


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Isolated creds dir + state.db; returns (creds_dir, db_path)."""
    creds = tmp_path / "creds"
    creds.mkdir()
    db = tmp_path / "state.db"
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.delenv("SLACK_USER_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_USER_TOKEN_PATH", raising=False)
    monkeypatch.delenv("SLACK_FLAG_PATH", raising=False)
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users (email TEXT PRIMARY KEY, role TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS connection_sharing "
        "(slug TEXT PRIMARY KEY, policy TEXT)"
    )
    conn.commit()
    conn.close()
    return creds, db


def _put_slack_token(creds: Path, email: str, scopes: str = "search:read,chat:write"):
    d = creds / "users" / email
    d.mkdir(parents=True, exist_ok=True)
    (d / "slack_user_token.json").write_text(json.dumps({
        "user_token": f"xoxp-{email.split('@')[0]}",
        "access_token": f"xoxp-{email.split('@')[0]}",
        "user_scope": scopes,
    }))
    (d / "slack_enabled.flag").touch()
    return d / "slack_user_token.json"


def _set(db: Path, sql: str, *params):
    conn = sqlite3.connect(str(db))
    conn.execute(sql, params)
    conn.commit()
    conn.close()


# --- registry / scaffolder: identity_mode is REQUIRED ------------------------

def test_registry_every_row_declares_identity_mode(env):
    from neo.core import integrations_registry as reg
    importlib.reload(reg)
    for i in reg.REGISTRY:
        assert i.identity_mode in reg.VALID_IDENTITY_MODES, i.slug


def test_registry_slack_is_personal_and_per_user_only(env):
    from neo.core import integrations_registry as reg
    slack = reg.get_integration("slack")
    assert slack.identity_mode == "personal"
    assert slack.per_user_only is True


def test_registry_status_payload_carries_identity_mode(env):
    from neo.core import integrations_registry as reg
    row = reg.status_for(reg.get_integration("slack"))
    assert row["identity_mode"] == "personal"


def test_scaffolder_rejects_missing_identity_mode():
    from neo.core import scaffold_integration as sc
    with pytest.raises(sc.ScaffoldError, match="identity_mode"):
        sc.IntegrationSpec(slug="widget", display_name="Widget", kind="api_key")


def test_scaffolder_rejects_bogus_identity_mode():
    from neo.core import scaffold_integration as sc
    with pytest.raises(sc.ScaffoldError, match="identity_mode"):
        sc.IntegrationSpec(
            slug="widget", display_name="Widget", kind="api_key",
            identity_mode="shared",
        )


def test_scaffolder_renders_identity_mode_into_registry_row():
    from neo.core import scaffold_integration as sc
    spec = sc.IntegrationSpec(
        slug="widget", display_name="Widget", kind="api_key",
        identity_mode="org",
    )
    assert 'identity_mode="org",' in sc._render_registry_row(spec)


def test_scaffolder_cli_requires_identity_mode(capsys):
    from neo.core import scaffold_integration as sc
    rc = sc.main(["--slug", "widget", "--display-name", "Widget",
                  "--kind", "api_key"])
    assert rc == 2
    assert "identity_mode" in capsys.readouterr().err


# --- choke point: personal mode / vault isolation ----------------------------

def test_forgery_regression_x_never_gets_y_token(env):
    """X requests slack; only Y's token exists → grant is NONE (never Y's)."""
    creds, _ = env
    from neo.core import connections
    _put_slack_token(creds, PARKER)
    grant = connections.credentials_for(BLAIR, "slack")
    assert grant.source == "none"
    assert grant.token_path is None
    assert grant.owner is None


def test_vault_isolation_own_token_resolves_only_own_dir(env):
    creds, _ = env
    from neo.core import connections
    _put_slack_token(creds, PARKER)
    own = _put_slack_token(creds, BLAIR)
    grant = connections.credentials_for(BLAIR, "slack")
    assert grant.source == "own"
    assert grant.token_path == own
    assert f"users/{PARKER}" not in str(grant.token_path)


def test_flat_slack_token_is_read_never_even_for_primary(env):
    """The legacy shared slack_user_token.json must never be read again."""
    creds, _ = env
    from neo.core import connections
    from neo.channels.slack import slack_api
    (creds / "slack_user_token.json").write_text(json.dumps({
        "user_token": "xoxp-SHARED-FORBIDDEN", "user_scope": "chat:write",
    }))
    (creds / "slack_enabled.flag").touch()
    grant = connections.credentials_for(ALEX, "slack")
    assert grant.source == "none"  # flat file is invisible to the choke point
    assert slack_api._user_token(None) is None
    assert slack_api._user_token(ALEX) is None
    assert slack_api.can_send_as_user(ALEX) is False


def test_forbid_flat_path_belt(env):
    creds, _ = env
    from neo.channels.slack import slack_api
    assert slack_api._forbid_flat_path(creds / "slack_user_token.json") is None
    keep = creds / "users" / BLAIR / "slack_user_token.json"
    assert slack_api._forbid_flat_path(keep) == keep


def test_slack_api_reads_requesters_own_vault_token(env):
    creds, _ = env
    from neo.channels.slack import slack_api
    _put_slack_token(creds, BLAIR)
    assert slack_api._user_token(BLAIR) == "xoxp-blair"
    assert slack_api.can_send_as_user(BLAIR) is True
    # ...and never someone else's:
    assert slack_api._user_token(PARKER) is None


def test_slack_send_path_refuses_forged_as_user_send(env, monkeypatch):
    """draft_send: X's as-user Slack card with only Y connected → clear error
    telling X to connect THEIR OWN Slack; nothing is ever posted."""
    creds, _ = env
    from neo.domain import draft_send
    from neo.channels.slack import slack_api
    _put_slack_token(creds, PARKER)  # only Y is connected

    posted = []
    def _boom(*a, **kw):
        posted.append((a, kw))
        raise AssertionError("outbound Slack call attempted")
    for fn in ("post_message", "send_dm", "open_dm"):
        monkeypatch.setattr(slack_api, fn, _boom)

    meta = {
        "type": "slack", "body": "hi", "to": "Parker Example",
        "send_as": "user", "_sender_email": BLAIR,
    }
    with pytest.raises(draft_send.DraftSendError) as ei:
        draft_send._send_slack(meta)
    msg = str(ei.value).lower()
    assert "connect" in msg
    assert BLAIR in msg  # the error names the person who must connect
    assert not posted


@pytest.mark.allow_send
def test_slack_send_path_uses_requesters_own_token(env, monkeypatch):
    creds, _ = env
    from neo.domain import draft_send
    from neo.channels.slack import slack_api
    _put_slack_token(creds, BLAIR)
    used_tokens = []

    class _FakeClient:
        def __init__(self, token=None):
            used_tokens.append(token)
        def conversations_open(self, users=None):
            return {"channel": {"id": "D123"}}
        def chat_postMessage(self, **kw):
            return {"ok": True, "ts": "1.0", "channel": kw.get("channel")}

    monkeypatch.setattr(slack_api, "WebClient", _FakeClient)
    monkeypatch.setattr(slack_api, "resolve_user", lambda s: "U0RILEY")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-bot")
    monkeypatch.setenv("VULCAN_ENV", "prod")  # env_guard: allow the mocked send
    meta = {
        "type": "slack", "body": "hi", "to": "Parker Example",
        "send_as": "user", "_sender_email": BLAIR,
    }
    draft_send._send_slack(meta)
    assert "xoxp-blair" in used_tokens
    assert "xoxp-parker" not in used_tokens


# --- choke point: org mode ----------------------------------------------------

def test_org_mode_grant_writes_attribution_row(env):
    creds, db = env
    from neo.core import connections
    (creds / "clickup_token.json").write_text('{"api_key": "pk_org"}')
    _set(db, "INSERT OR REPLACE INTO users(email, role) VALUES (?, ?)",
         BLAIR, "member")
    _set(db, "INSERT OR REPLACE INTO connection_sharing(slug, policy) "
             "VALUES (?, ?)", "clickup", "org")
    grant = connections.credentials_for(
        BLAIR, "clickup", action="roster_read", task_number=42,
    )
    assert grant.source == "org"
    assert grant.available
    conn = sqlite3.connect(str(db))
    row = conn.execute(
        "SELECT requester, app, mode, source, action, task_number "
        "FROM connection_use_log ORDER BY id DESC LIMIT 1"
    ).fetchone()
    conn.close()
    # `mode` is the ROW'S DECLARED mode; `source` is the leg that actually
    # served the grant. clickup became identity_mode="split"
    # (everyone has their own ClickUp account), so a member with no personal
    # token connected still falls through to the org leg -- split/org -- and
    # the attribution row says so. That distinction is the point of logging
    # both fields; test_connection_accounts.py pins the org-row case beside it.
    assert row == (BLAIR, "clickup", "split", "org", "roster_read", 42)


def test_org_mode_guest_always_denied(env):
    creds, db = env
    from neo.core import connections
    (creds / "clickup_token.json").write_text('{"api_key": "pk_org"}')
    _set(db, "INSERT OR REPLACE INTO users(email, role) VALUES (?, ?)",
         GUEST, "guest")
    _set(db, "INSERT OR REPLACE INTO connection_sharing(slug, policy) "
             "VALUES (?, ?)", "clickup", "org")  # even the loosest policy
    grant = connections.credentials_for(GUEST, "clickup")
    assert grant.source == "none"
    assert grant.token_path is None
    assert grant.deny_reason and "guest" in grant.deny_reason.lower()


def test_org_mode_approve_policy_needs_approval_not_token(env):
    creds, db = env
    from neo.core import connections
    (creds / "clickup_token.json").write_text('{"api_key": "pk_org"}')
    _set(db, "INSERT OR REPLACE INTO users(email, role) VALUES (?, ?)",
         BLAIR, "member")
    # default policy is approve (no row needed) — assert explicitly anyway
    _set(db, "INSERT OR REPLACE INTO connection_sharing(slug, policy) "
             "VALUES (?, ?)", "clickup", "approve")
    grant = connections.credentials_for(BLAIR, "clickup")
    assert grant.requires_approval is True
    assert grant.token_path is None  # the approval flow hands out access
    assert not grant.available


def test_legacy_resolve_connection_guest_denial_intact(env):
    """The pre-existing guest fence in resolve_connection still holds."""
    creds, db = env
    from neo.core import connections
    (creds / "clickup_token.json").write_text('{"api_key": "pk_org"}')
    _set(db, "INSERT OR REPLACE INTO users(email, role) VALUES (?, ?)",
         GUEST, "guest")
    _set(db, "INSERT OR REPLACE INTO connection_sharing(slug, policy) "
             "VALUES (?, ?)", "clickup", "org")
    res = connections.resolve_connection(GUEST, "clickup")
    assert res.source == "none"
    assert res.deny_reason


# --- split mode: delegated email stays own-or-nothing -------------------------

def test_split_ms_graph_personal_leg_prefers_own_vault(env):
    creds, _ = env
    from neo.core import connections
    d = creds / "users" / BLAIR
    d.mkdir(parents=True)
    own = d / "ms_graph_token.json"
    own.write_text('{"access_token": "blair-graph"}')
    grant = connections.credentials_for(BLAIR, "ms_graph")
    assert grant.source == "own"
    assert grant.token_path == own


def test_delegated_email_send_never_falls_back_to_primary(env):
    creds, _ = env
    from neo.domain import draft_send
    # Primary's flat token exists; teammate has NO mailbox of their own.
    (creds / "ms_graph_token.json").write_text('{"access_token": "alex-graph"}')
    with pytest.raises(draft_send.DraftSendError, match="no Microsoft mailbox"):
        draft_send._delegated_token_path({"_sender_email": BLAIR})


def test_delegated_email_send_uses_own_mailbox(env):
    creds, _ = env
    from neo.domain import draft_send
    d = creds / "users" / BLAIR
    d.mkdir(parents=True)
    (d / "ms_graph_token.json").write_text('{"access_token": "blair-graph"}')
    tp = draft_send._delegated_token_path({"_sender_email": BLAIR})
    assert tp == d / "ms_graph_token.json"


# --- OAuth callback persists into the signed-in user's vault ------------------

def test_slack_oauth_persist_targets_signed_in_users_vault(env):
    creds, _ = env
    # The generic engine (neo.domain.app_auth) writes where connections
    # resolves for the slug: the slack record's per-user vault paths.
    from neo.domain import app_auth
    out = app_auth.persist("slack", {"access_token": "x"}, BLAIR)
    assert out == creds / "users" / BLAIR / "slack_user_token.json"
    assert (creds / "users" / BLAIR / "slack_enabled.flag").exists()
