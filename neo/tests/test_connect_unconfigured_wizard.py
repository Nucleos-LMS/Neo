"""An unconfigured integration must route Connect into the SETUP WIZARD —
never a 500 (Alex: tapping Reconnect on staging Slack returned
Internal Server Error because /auth/slack/start raised on a missing client)."""
import sys
from pathlib import Path


import pytest

pytest.importorskip("authlib")
from fastapi.testclient import TestClient  # noqa: E402


class _FakeOAuthClient:
    def __init__(self, info): self.userinfo = info
    async def authorize_access_token(self, request): return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, info): self.userinfo = info
    def create_client(self, name): return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g"); monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g")
    # point every client-config lookup at an EMPTY dir = nothing configured
    monkeypatch.setenv("SLACK_OAUTH_CLIENT_PATH", str(tmp_path / "missing.json"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    import neo.web.app as vulcan_app_mod
    app = vulcan_app_mod.create_app()
    app.state.oauth = _FakeOAuth({"email": "alex@example.com", "name": "Alex"})
    # https base URL: the session cookie is Secure, so an http
    # test client silently drops it and every hop lands on /login.
    c = TestClient(app, base_url="https://testserver")
    r = c.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302
    return c


def test_slack_start_unconfigured_redirects_to_wizard(client):
    # 307 = the app's own trailing-slash/route redirect hop; follow it and
    # assert the DESTINATION is the wizard, not a 500.
    r = client.get("/auth/slack/start", follow_redirects=False)
    assert r.status_code in (302, 307), r.text
    loc = r.headers.get("location", "")
    assert "setup-wizard" in loc, loc
    assert loc.startswith("/app/"), loc


def test_connect_card_route_points_at_wizard_when_unconfigured(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    from neo.web.routes.tasks import _connect_start_route
    from neo.core import integrations_registry as reg
    integ = reg.get_integration("slack")
    # The wizard lives in the app (/app/...), never on the retired Jinja
    # page — that redirect is what made Connect look like it broke the CSS.
    assert _connect_start_route(integ) == "/app/integrations?setup=slack#setup-wizard"
    assert _connect_start_route(integ, viewer_is_super=False).startswith("/app/integrations")
