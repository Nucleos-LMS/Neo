"""Tests for the web app /integrations dashboard.

Covers acceptance criteria from the integrations-dashboard ticket:

  - test_integrations_lists_all_known
  - test_integrations_status_connected_when_token_fresh
  - test_integrations_status_expired_when_token_past_expiry
  - test_integrations_disconnect_moves_file_to_sidecar
  - test_integrations_refresh_writes_new_token
  - test_integrations_refresh_surfaces_api_error_inline
  - test_integrations_api_key_validation_calls_provider
  - test_integrations_oauth_connect_redirects_to_existing_start_route
  - test_integrations_requires_session_auth

Hermetic: no real HTTP, no real credentials dir. We point
``NEO_CREDS_DIR`` at a tmp_path and monkeypatch the
registry's tiny HTTP helpers so refresh/validate roundtrips are
deterministic.
"""
from __future__ import annotations

import importlib
import json
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402


# ---------------------------------------------------------------------------
# Fake OAuth + login helpers — match the scaffold tests' shape.
# ---------------------------------------------------------------------------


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
    creds = tmp_path / "creds"
    creds.mkdir()
    db_path = tmp_path / "web-test.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db_path))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "m-id")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "m-secret")
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    return {"db_path": db_path, "creds_dir": creds}


@pytest.fixture
def registry(web_env):
    """The fresh registry module + the temp creds dir it points at."""
    from neo.core import integrations_registry as reg
    importlib.reload(reg)
    return reg


@pytest.fixture
def web_app(web_env, registry):
    import neo.web.app as web_app_mod
    importlib.reload(web_app_mod)
    import neo.web.routes.integrations as integ_route_mod
    importlib.reload(integ_route_mod)
    return web_app_mod.create_app()


@pytest.fixture
def client(web_app):
    return TestClient(web_app, base_url="https://testserver")


def _login(client, app, email: str = "alex@example.com"):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _post_csrf(client) -> str:
    """Hit /integrations once so a CSRF token is minted onto the session
    cookie. We extract it from the rendered HTML — the form input value
    is what the route expects back."""
    r = client.get("/integrations")
    assert r.status_code == 200, r.text
    # The CSRF token appears in every action form's hidden input. Grab
    # the first one — they're all the same per-session value.
    needle = 'name="csrf_token" value="'
    idx = r.text.find(needle)
    assert idx != -1, "no CSRF input rendered on /integrations"
    start = idx + len(needle)
    end = r.text.find('"', start)
    return r.text[start:end]


def _write_token(creds: Path, name: str, blob: dict) -> Path:
    p = creds / name
    p.write_text(json.dumps(blob))
    return p


def _write_flag(creds: Path, name: str) -> Path:
    p = creds / name
    p.touch()
    return p


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_integrations_requires_session_auth(client):
    r = client.get("/integrations", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/login"


def test_integrations_lists_all_known(client, web_app, registry):
    """Acceptance #1: the page lists every slug in the registry."""
    _login(client, web_app)
    r = client.get("/integrations")
    assert r.status_code == 200, r.text
    body = r.text
    for integ in registry.REGISTRY:
        assert f'data-slug="{integ.slug}"' in body, (
            f"row for {integ.slug} ({integ.display_name}) missing from /integrations"
        )
        # Jinja HTML-escapes names — "BILL Spend & Expense" renders as
        # &amp;, so compare against the ESCAPED form, not the raw string.
        import html as _html
        assert _html.escape(integ.display_name) in body


def test_integrations_status_connected_when_token_fresh(
    client, web_app, web_env, registry,
):
    """A token with expires_at in the future + the flag in place → connected."""
    creds = web_env["creds_dir"]
    future = int(time.time()) + 3600
    _write_token(creds, "ms_graph_token.json", {
        "access_token": "at",
        "refresh_token": "rt",
        "expires_at": future,
        "issued_at": int(time.time()) - 120,
        "scope": "openid offline_access Files.ReadWrite.All",
        "preferred_username": "alex@example.com",
    })
    _write_flag(creds, "ms_graph_enabled.flag")

    _login(client, web_app)
    r = client.get("/integrations")
    assert r.status_code == 200, r.text
    # The ms_graph row must carry the connected status class.
    body = r.text
    assert 'data-slug="ms_graph"' in body
    # Locate the ms_graph row by its data-slug and check the status
    # class on the surrounding <li>.
    chunk_start = body.find('data-slug="ms_graph"')
    li_start = body.rfind("<li", 0, chunk_start)
    li_end = body.find("</li>", chunk_start)
    li = body[li_start:li_end]
    assert "integration-row-connected" in li, (
        f"ms_graph row not marked connected: {li[:600]}"
    )
    assert "alex@example.com" in li


def test_integrations_status_expired_when_token_past_expiry(
    client, web_app, web_env, registry,
):
    """expires_at <= now with nothing that can self-heal → expired.

    NOTE the missing refresh_token. ms_graph carries auto_refresh=True, so a
    past-expiry stamp on a token that still HAS a refresh token is normal —
    the next API call mints a fresh one, and status_for reports it connected
    because there is nothing for a human to do. The actionable state, and the
    one this pins, is expired with no way back without a reconnect.
    """
    creds = web_env["creds_dir"]
    past = int(time.time()) - 10
    _write_token(creds, "ms_graph_token.json", {
        "access_token": "at",
        "expires_at": past,
        "issued_at": int(time.time()) - 4000,
    })
    _write_flag(creds, "ms_graph_enabled.flag")

    _login(client, web_app)
    r = client.get("/integrations")
    assert r.status_code == 200
    body = r.text
    chunk_start = body.find('data-slug="ms_graph"')
    li_start = body.rfind("<li", 0, chunk_start)
    li_end = body.find("</li>", chunk_start)
    li = body[li_start:li_end]
    assert "integration-row-expired" in li, li[:600]


def test_integrations_disconnect_moves_file_to_sidecar(
    client, web_app, web_env, registry,
):
    """POST /integrations/<slug>/disconnect → token+flag relocated under
    ``.disconnected/`` with timestamps. Original paths gone."""
    creds = web_env["creds_dir"]
    token_path = _write_token(creds, "ms_graph_token.json", {
        "access_token": "at", "refresh_token": "rt",
        "expires_at": int(time.time()) + 600,
    })
    flag_path = _write_flag(creds, "ms_graph_enabled.flag")

    _login(client, web_app)
    csrf = _post_csrf(client)
    r = client.post(
        "/integrations/ms_graph/disconnect",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/integrations"

    assert not token_path.exists(), "token file must be moved, not left in place"
    assert not flag_path.exists(), "flag file must be moved too"
    sidecar = creds / ".disconnected"
    assert sidecar.exists()
    backups = list(sidecar.iterdir())
    # One token + one flag = two relocated artifacts.
    names = [b.name for b in backups]
    assert any("ms_graph_token.json.disconnected." in n for n in names), names
    assert any("ms_graph_enabled.flag.disconnected." in n for n in names), names

    # Follow the 303: the flash says it happened and names no server file.
    r2 = client.get("/integrations")
    assert ": disconnected" in r2.text
    assert ".disconnected." not in r2.text


def test_integrations_refresh_writes_new_token(
    client, web_app, web_env, registry, monkeypatch,
):
    """POST /<slug>/refresh → stored access_token replaced; expires_at updated."""
    creds = web_env["creds_dir"]
    _write_token(creds, "ms_graph_token.json", {
        "access_token": "old-at",
        "refresh_token": "rt-old",
        "expires_at": int(time.time()) - 50,
        "tenant_id": "tenant-xyz",
        "client_id": "client-xyz",
    })
    _write_flag(creds, "ms_graph_enabled.flag")

    captured: dict = {}

    def fake_post(url, form, *, headers=None):
        captured["url"] = url
        captured["form"] = form
        return 200, json.dumps({
            "access_token": "new-at",
            "refresh_token": "rt-new",
            "expires_in": 3600,
            "scope": "openid offline_access",
            "token_type": "Bearer",
        })

    monkeypatch.setattr(registry, "_http_post_form", fake_post)

    _login(client, web_app)
    csrf = _post_csrf(client)
    r = client.post(
        "/integrations/ms_graph/refresh",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text

    # Hit Microsoft's v2.0 token endpoint with the tenant from the token.
    assert "login.microsoftonline.com/tenant-xyz/oauth2/v2.0/token" in captured["url"]
    assert captured["form"]["grant_type"] == "refresh_token"
    assert captured["form"]["refresh_token"] == "rt-old"

    # New token persisted with rotated values; the refresh_token also
    # rotates (Microsoft does this every grant).
    persisted = json.loads((creds / "ms_graph_token.json").read_text())
    assert persisted["access_token"] == "new-at"
    assert persisted["refresh_token"] == "rt-new"
    # expires_at is in the future again.
    assert persisted["expires_at"] > int(time.time())


def test_integrations_refresh_surfaces_api_error_inline(
    client, web_app, web_env, registry, monkeypatch,
):
    """When the provider rejects the refresh, the page must render the
    provider's actual error message — not just "expired"."""
    creds = web_env["creds_dir"]
    _write_token(creds, "ms_graph_token.json", {
        "access_token": "old", "refresh_token": "rt",
        "expires_at": int(time.time()) - 50,
    })
    _write_flag(creds, "ms_graph_enabled.flag")

    def fake_post(url, form, *, headers=None):
        return 400, json.dumps({
            "error": "invalid_grant",
            "error_description": "AADSTS70008: The provided authorization code or refresh token has expired",
        })

    monkeypatch.setattr(registry, "_http_post_form", fake_post)

    _login(client, web_app)
    csrf = _post_csrf(client)
    r = client.post(
        "/integrations/ms_graph/refresh",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303

    r2 = client.get("/integrations")
    assert r2.status_code == 200
    body = r2.text
    assert "refresh failed" in body
    # Provider error string surfaced inline (not hidden in logs).
    assert "invalid_grant" in body or "AADSTS70008" in body


def test_integrations_api_key_validation_calls_provider(
    client, web_app, web_env, registry, monkeypatch,
):
    """POST /clickup/key → makes one GET to ClickUp's /user; on 200 the
    new key is persisted. On non-200 the existing token is untouched and
    the provider error surfaces."""
    creds = web_env["creds_dir"]
    # Seed a stale key so we can verify it gets overwritten.
    _write_token(creds, "clickup_token.json", {"api_key": "pk_old", "team_id": "9"})
    _write_flag(creds, "clickup_enabled.flag")

    calls: list[dict] = []

    def fake_get(url, headers):
        calls.append({"url": url, "headers": dict(headers)})
        if "pk_good" in headers.get("Authorization", ""):
            return 200, json.dumps({"user": {"id": 1}})
        return 401, json.dumps({"err": "ECODE_NO_AUTH"})

    monkeypatch.setattr(registry, "_http_get_with_auth", fake_get)

    _login(client, web_app)
    csrf = _post_csrf(client)

    # Bad key → rejected, file unchanged, error surfaces.
    r = client.post(
        "/integrations/clickup/key",
        data={"csrf_token": csrf, "api_key": "pk_bad"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    persisted = json.loads((creds / "clickup_token.json").read_text())
    assert persisted["api_key"] == "pk_old", "bad key must not overwrite stored value"
    r2 = client.get("/integrations")
    assert "rotate rejected" in r2.text
    assert "ECODE_NO_AUTH" in r2.text or "HTTP 401" in r2.text

    # Good key → accepted, persisted, ClickUp /user was hit.
    r3 = client.post(
        "/integrations/clickup/key",
        data={"csrf_token": csrf, "api_key": "pk_good"},
        follow_redirects=False,
    )
    assert r3.status_code == 303
    persisted2 = json.loads((creds / "clickup_token.json").read_text())
    assert persisted2["api_key"] == "pk_good"
    # team_id from the prior file is preserved (we update key only).
    assert persisted2["team_id"] == "9"
    # Provider was actually called.
    assert any(
        c["url"] == "https://api.clickup.com/api/v2/user" for c in calls
    ), calls


def test_integrations_oauth_connect_redirects_to_existing_start_route(
    client, web_app, web_env, registry,
):
    """Salesforce is the disconnected slug in the seed list; the row's
    Connect button must link to /auth/salesforce/start so the dashboard
    reuses the existing per-provider OAuth flow rather than re-implementing
    one."""
    _login(client, web_app)
    r = client.get("/integrations")
    assert r.status_code == 200
    body = r.text
    chunk_start = body.find('data-slug="salesforce"')
    li_start = body.rfind("<li", 0, chunk_start)
    li_end = body.find("</li>", chunk_start)
    li = body[li_start:li_end]
    assert 'href="/auth/salesforce/start"' in li, (
        f"salesforce row missing Connect link: {li[:600]}"
    )
    # And the row is rendered as disconnected (no token file under the
    # temp creds dir).
    assert "integration-row-disconnected" in li


# ---------------------------------------------------------------------------
# Extra hardening — CSRF rejection
# ---------------------------------------------------------------------------


def test_integrations_post_rejects_missing_csrf(
    client, web_app, web_env, registry,
):
    """A POST without the per-session CSRF token is rejected with 400 —
    not silently accepted by the same-origin session cookie alone."""
    creds = web_env["creds_dir"]
    _write_token(creds, "ms_graph_token.json", {"access_token": "at"})

    _login(client, web_app)
    # No CSRF supplied.
    r = client.post(
        "/integrations/ms_graph/disconnect",
        data={"csrf_token": "wrong-value"},
        follow_redirects=False,
    )
    assert r.status_code == 400
    # Token file is untouched.
    assert (creds / "ms_graph_token.json").exists()


