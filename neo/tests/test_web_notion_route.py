"""Tests for /auth/notion/start + /auth/notion/callback (ticket: notion-oauth-wire-up).

The web route layer is the only place Alex can mint a Notion OAuth
token without dropping a JSON blob into the real credentials dir/
by hand. These tests pin:

  - /auth/notion/start redirects unauthenticated users to /login
  - signed-in users get redirected to Notion's authorize URL with a CSRF state
  - the state is round-tripped on the callback (mismatch → 400)
  - on a successful token exchange the token + flag file are persisted
    with the OAuth-canonical field names (access_token, refresh_token,
    workspace_*) so the Notion wrapper can load them as-is
  - a token-exchange failure surfaces inline (5xx HTML, not a stack trace)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402
from neo.web.tests.press_connect import agree  # noqa: E402


# --- helpers ---------------------------------------------------------------


class _FakeOAuthClient:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    def create_client(self, name: str):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def web_env(monkeypatch, tmp_path):
    db_path = tmp_path / "web-test.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db_path))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "m-id")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "m-secret")
    # Steer the notion route's persistence to a temp dir so it doesn't
    # write into the real credentials dir in tests.
    client_cfg = tmp_path / "notion_oauth_client.json"
    client_cfg.write_text(json.dumps({
        "client_id": "notion-cid",
        "client_secret": "notion-csec",
        "redirect_uri": "https://neo.example/auth/notion/callback",
        "authorization_endpoint": "https://api.notion.com/v1/oauth/authorize",
        "token_endpoint": "https://api.notion.com/v1/oauth/token",
    }))
    monkeypatch.setenv("NOTION_OAUTH_CLIENT_PATH", str(client_cfg))
    monkeypatch.setenv("NOTION_TOKEN_PATH", str(tmp_path / "notion_token.json"))
    monkeypatch.setenv("NOTION_FLAG_PATH", str(tmp_path / "notion_enabled.flag"))
    return tmp_path


@pytest.fixture
def web_app(web_env):
    import importlib

    import neo.web.app as web_app_mod
    importlib.reload(web_app_mod)
    return web_app_mod.create_app()


@pytest.fixture
def client(web_app):
    # https base URL so the Secure session cookie set by SessionMiddleware
    # (https_only=True in neo/web/app.py) is sent on follow-up requests.
    # Matches the test_vulcan_clickup_route fixture.
    return TestClient(web_app, base_url="https://testserver")


def _login(client, app, email: str = "alex@example.com"):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


# --- tests -----------------------------------------------------------------


def test_start_redirects_unauthenticated_to_login(client):
    """Anonymous /auth/notion/start → /login (don't mint a token for a
    drive-by visitor)."""
    r = client.get("/auth/notion/start", follow_redirects=False)
    assert r.status_code in (302, 307)
    assert r.headers["location"] == "/login"


def test_start_redirects_to_notion_authorize_with_state(client, web_app):
    """Acceptance: a signed-in user hitting /auth/notion/start is bounced
    to Notion's authorize URL with the registered client_id + a CSRF state."""
    _login(client, web_app)
    r = client.get("/auth/notion/start", follow_redirects=False)
    assert r.status_code in (302, 307), r.text
    loc = r.headers["location"]
    assert loc.startswith("https://api.notion.com/v1/oauth/authorize"), loc
    assert "client_id=notion-cid" in loc
    assert "response_type=code" in loc
    assert "state=" in loc
    # owner=user is required by Notion's public-integration flow
    assert "owner=user" in loc


def test_callback_state_mismatch_rejected(client, web_app):
    """A spoofed callback (state doesn't match the session) must 400.
    This is the CSRF protection contract; losing it would let a third
    party mint a token against Alex's session."""
    _login(client, web_app)
    # Plant a known state by walking the start handshake first.
    r = client.get("/auth/notion/start", follow_redirects=False)
    assert r.headers["location"].startswith("https://api.notion.com")
    r = client.get(
        "/auth/notion/callback?code=abc&state=NOT_THE_REAL_STATE",
        follow_redirects=False,
    )
    assert r.status_code == 400, r.text


def test_callback_persists_token_and_flag(client, web_app, web_env, monkeypatch):
    """Acceptance: a valid callback exchanges the code, writes the token
    JSON in the OAuth-canonical shape (access_token + workspace metadata),
    and creates the enable flag. This is what the Notion wrapper picks
    up on its next run."""
    _login(client, web_app)

    # Walk the start route first so the session carries a valid state.
    r = client.get("/auth/notion/start", follow_redirects=False)
    loc = r.headers["location"]
    state = dict(p.split("=", 1) for p in loc.split("?", 1)[1].split("&"))["state"]

    import neo.web.routes.notion as notion_route

    def fake_exchange(cfg, code):
        # Notion's documented public-integration response (no expires_in,
        # no refresh_token by default).
        assert code == "the-code"
        assert cfg["client_id"] == "notion-cid"
        return {
            "access_token": "secret_oauth_at",
            "token_type": "bearer",
            "bot_id": "bot-1",
            "workspace_id": "ws-1",
            "workspace_name": "Exampleco",
            "workspace_icon": None,
            "owner": {"type": "user", "user": {"id": "u-1"}},
        }

    monkeypatch.setattr(notion_route, "_exchange_code", fake_exchange)

    r = agree(client, f"/auth/notion/callback?code=the-code&state={state}")
    assert r.status_code == 200, r.text
    assert "Notion connected" in r.text
    assert "Exampleco" in r.text

    token_path = web_env / "notion_token.json"
    flag_path = web_env / "notion_enabled.flag"
    assert token_path.exists(), "token file not written"
    assert flag_path.exists(), "enable flag not written"

    persisted = json.loads(token_path.read_text())
    # OAuth-canonical field name (NOT api_key) — the contract neo/domain/notion.py
    # depends on after the rewrite.
    assert persisted["access_token"] == "secret_oauth_at"
    assert persisted["workspace_name"] == "Exampleco"
    assert persisted["workspace_id"] == "ws-1"
    assert persisted["bot_id"] == "bot-1"
    # A token without expires_in must NOT carry expires_at (Notion public
    # integration tokens are long-lived; faking an expires_at would make
    # the dashboard show "needs refresh" on a healthy connection).
    assert "expires_at" not in persisted


def test_callback_with_expires_in_records_absolute_expiry(
    client, web_app, web_env, monkeypatch,
):
    """If Notion (or a future variant of the flow) returns ``expires_in``,
    persist ``expires_at = now + expires_in`` so the wrapper can compute
    preemptive refresh against an absolute timestamp."""
    _login(client, web_app)
    r = client.get("/auth/notion/start", follow_redirects=False)
    state = dict(
        p.split("=", 1) for p in r.headers["location"].split("?", 1)[1].split("&")
    )["state"]

    import neo.web.routes.notion as notion_route

    monkeypatch.setattr(notion_route, "_exchange_code", lambda cfg, code: {
        "access_token": "at",
        "refresh_token": "rt",
        "expires_in": 3600,
        "token_type": "bearer",
    })

    r = agree(client, f"/auth/notion/callback?code=c&state={state}")
    assert r.status_code == 200, r.text

    persisted = json.loads((web_env / "notion_token.json").read_text())
    assert persisted["access_token"] == "at"
    assert persisted["refresh_token"] == "rt"
    # expires_at is absolute; just check it's stamped (and roughly an hour
    # ahead of issued_at — avoiding a wall-clock dependency in the test).
    assert "expires_at" in persisted
    assert persisted["expires_at"] - persisted["issued_at"] == 3600


def test_callback_token_exchange_failure_renders_500_html(
    client, web_app, monkeypatch,
):
    """A token-exchange error must render an inline 500 page so Alex sees
    what the provider said — NOT a stack trace dump."""
    _login(client, web_app)
    r = client.get("/auth/notion/start", follow_redirects=False)
    state = dict(
        p.split("=", 1) for p in r.headers["location"].split("?", 1)[1].split("&")
    )["state"]

    import neo.web.routes.notion as notion_route

    def fail(cfg, code):
        raise RuntimeError("provider down")
    monkeypatch.setattr(notion_route, "_exchange_code", fail)

    r = agree(client, f"/auth/notion/callback?code=c&state={state}")
    assert r.status_code == 500, r.text
    assert "Token exchange failed" in r.text
    assert "provider down" in r.text


def test_callback_provider_error_renders_inline(client, web_app):
    """Notion redirects with ?error=access_denied when Alex clicks Cancel
    on the consent page — surface that error inline rather than treating
    it as a 500."""
    _login(client, web_app)
    r = client.get(
        "/auth/notion/callback?error=access_denied&error_description=user+rejected",
        follow_redirects=False,
    )
    assert r.status_code == 400
    assert "access_denied" in r.text
    assert "user rejected" in r.text


def test_a_refused_answer_never_shows_its_tokens(client, web_app, monkeypatch):
    import neo.web.routes.notion as notion_route
    monkeypatch.setattr(notion_route, "_exchange_code", lambda cfg, code: {
        "refresh_token": "RT-SECRET", "error": "invalid_grant"})
    _login(client, web_app)
    r = client.get("/auth/notion/start", follow_redirects=False)
    state = r.headers["location"].split("state=")[1].split("&")[0]
    r = agree(client, f"/auth/notion/callback?code=c&state={state}")
    assert r.status_code == 400 and "invalid_grant" in r.text and "SECRET" not in r.text
