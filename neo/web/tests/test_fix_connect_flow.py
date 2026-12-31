"""Connect-flow fixes from an earlier task (audit: connections.md + google.md).

A second user could not connect anything:

  1. /api/connect/catalog cut the list at 80 tiles and the sheet searched
     only what it was given, so app #81+ could not be found at all.
  2. GET /auth/google/connect/<slug> died at nginx with "upstream sent too
     big header": authlib kept each pending OAuth state (the whole authorize
     URL again) inside the cookie session, next to a 5-account roster.
  3. Signing in to Neo wrote a login-only Google token (openid/email/profile,
     no refresh token) into the google_primary slot and announced
     "Google reconnected", so "Google" read Connected with no Gmail access.
  4. The catalog said "Connected" / "N accounts" and never WHICH account.
  5. The card's named address never reached Google, and a different account
     coming back was bound silently.

Paths are relative to this file (tests import the tree they live in).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

pytest.importorskip("authlib")

PRIMARY = "owner@example.com"
MEMBER = "devon.example@example.com"
ROSTER = [f"person{i}.example@example.com" for i in range(4)] + [MEMBER]
HEADER_BUDGET = 3500  # nginx's default proxy buffer is one 4 KB page


@pytest.fixture
def env(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", ",".join([PRIMARY, *ROSTER]))
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use")
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_PRIMARY_USER", PRIMARY)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "m-id")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "m-secret")
    monkeypatch.setenv("MICROSOFT_TENANT_ID", "common")
    from neo.core import connections
    monkeypatch.setattr(connections, "_primary", lambda: PRIMARY)
    # No task store work on a sign-in: record the reconnect notices instead.
    from neo.web.routes import tasks as tasks_routes
    notices: list[dict] = []
    monkeypatch.setattr(tasks_routes, "notify_connection_restored",
                        lambda app, **kw: notices.append(kw))
    return {"creds": creds, "notices": notices}


@pytest.fixture
def app(env):
    import neo.web.app as m
    return m.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


class _FakeClient:
    def __init__(self, token):
        self.token = token

    async def authorize_access_token(self, request):
        return dict(self.token)


class _FakeOAuth:
    def __init__(self, token):
        self.token = token

    def create_client(self, name):
        return _FakeClient(self.token)


def _login_token(email):
    """What Google hands the Neo SIGN-IN client: login scopes, no refresh."""
    return {"access_token": f"at-{email}", "token_type": "Bearer",
            "expires_in": 3599, "scope": "openid email profile "
            "https://www.googleapis.com/auth/userinfo.email "
            "https://www.googleapis.com/auth/userinfo.profile",
            "userinfo": {"email": email, "name": email.split("@")[0]}}


def _sign_in(client, app, email):
    real = app.state.oauth
    app.state.oauth = _FakeOAuth(_login_token(email))
    try:
        r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    finally:
        app.state.oauth = real
    assert r.status_code == 302, r.text


def _offline_metadata(oauth):
    """Pre-load discovery documents so authorize_redirect never hits the
    network (authlib skips the fetch once ``_loaded_at`` is present)."""
    meta = {
        "google": {"authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
                   "token_endpoint": "https://oauth2.googleapis.com/token",
                   "jwks_uri": "https://www.googleapis.com/oauth2/v3/certs",
                   "issuer": "https://accounts.google.com"},
        "microsoft": {"authorization_endpoint":
                      "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
                      "token_endpoint":
                      "https://login.microsoftonline.com/common/oauth2/v2.0/token",
                      "jwks_uri": "https://login.microsoftonline.com/common/discovery/v2.0/keys",
                      "issuer": "https://login.microsoftonline.com/common/v2.0"},
    }
    for name, m in meta.items():
        c = oauth.create_client(name)
        c.server_metadata.update(m)
        c.server_metadata["_loaded_at"] = time.time()


def _header_bytes(resp) -> int:
    return sum(len(k) + len(v) + 4 for k, v in resp.headers.raw)


# ---------------------------------------------------------------------------
# 1. The catalog returns every tile
# ---------------------------------------------------------------------------

def test_catalog_returns_every_tile_with_120_apps(client, app, monkeypatch):
    from neo.core import integrations_registry
    rows = [{"slug": f"zz_app_{i:03d}", "display_name": f"Zz App {i:03d}",
             "status": "disconnected"} for i in range(120)]
    monkeypatch.setattr(integrations_registry, "list_groups", lambda *a, **k: {"rows": rows})
    _sign_in(client, app, MEMBER)
    body = client.get("/api/connect/catalog").json()
    ids = {t["id"] for t in body["apps"]}
    assert len(body["apps"]) == body["total"], "every tile is returned"
    assert "zz_app_119" in ids, "the last-alphabetical app must be reachable"
    hit = client.get("/api/connect/catalog", params={"q": "Zz App 119"}).json()["apps"]
    assert [t["id"] for t in hit] == ["zz_app_119"]


# ---------------------------------------------------------------------------
# 2. Redirect headers stay inside nginx's buffer
# ---------------------------------------------------------------------------

def test_google_connect_redirect_header_budget(client, app):
    """5-account roster + an abandoned Microsoft sign-in + an abandoned Google
    sign-in, then Connect "Google (your account)": the 302 must fit."""
    for email in ROSTER:  # MEMBER last -> active
        _sign_in(client, app, email)
    _offline_metadata(app.state.oauth)
    for url in ("/auth/microsoft/login?interactive=1", "/auth/google/login?interactive=1"):
        r = client.get(url, follow_redirects=False)
        assert r.status_code == 302, (url, r.text[:300])
    r = client.get("/auth/google/connect/google_personal", follow_redirects=False)
    assert r.status_code == 302, r.text[:300]
    assert r.headers["location"].startswith("https://accounts.google.com/")
    size = _header_bytes(r)
    print(f"\nHEADER_BYTES={size}")
    assert size < HEADER_BUDGET, f"{size} header bytes (budget {HEADER_BUDGET})"
    # And it does not grow when the person retries.
    for _ in range(3):
        r = client.get("/auth/google/connect/google_personal", follow_redirects=False)
    assert _header_bytes(r) < HEADER_BUDGET


def test_state_lives_server_side_and_callback_still_validates(client, app):
    """The cookie keeps only a marker; the callback still finds the state."""
    _sign_in(client, app, MEMBER)
    _offline_metadata(app.state.oauth)
    r = client.get("/auth/google/connect/google_personal", follow_redirects=False)
    from urllib.parse import parse_qs, urlparse
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    goog = app.state.oauth.create_client("google")
    assert goog.framework.cache is not None, "OAuth registry needs a server-side cache"
    sess = SimpleNamespace(session={f"_state_google_{state}": {"exp": time.time() + 60}})
    data = asyncio.run(goog.framework.get_state_data(sess.session, state))
    assert data and data.get("redirect_uri", "").endswith("/auth/google/callback")
    # Without the session marker (another browser) the state is refused.
    assert asyncio.run(goog.framework.get_state_data({}, state)) is None


# ---------------------------------------------------------------------------
# 3. Signing in to Neo is not a Google connection
# ---------------------------------------------------------------------------

def test_non_primary_login_does_not_connect_google_primary(client, app, env):
    from neo.core import connections, integrations_registry
    _sign_in(client, app, MEMBER)
    integ = integrations_registry.get_integration("google_primary")
    st = integrations_registry.status_for(integ, MEMBER)
    assert st["status"] != "connected", st
    assert not [n for n in env["notices"] if n.get("slug") == "google_primary"], env["notices"]
    p = connections.token_path(MEMBER, "google_primary")
    assert not (p and p.exists()), "a login-only token must not fill the data slot"


def test_status_for_treats_a_stale_login_only_token_as_not_connected(env):
    """Files already on disk from before the fix (the 12:50 sign-in)."""
    from neo.core import connections, integrations_registry
    p = connections.token_path(MEMBER, "google_primary")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"access_token": "x", "expires_at": int(time.time()) + 3000,
                             "issued_at": int(time.time()), "account": MEMBER,
                             "scope": "openid email profile"}))
    st = integrations_registry.status_for(integrations_registry.get_integration("google_primary"), MEMBER)
    assert st["status"] == "disconnected", st
    # A real data grant in the same slot still counts.
    p.write_text(json.dumps({"access_token": "x", "refresh_token": "r",
                             "expires_at": int(time.time()) + 3000, "account": MEMBER,
                             "scope": "openid https://www.googleapis.com/auth/gmail.readonly"}))
    st = integrations_registry.status_for(integrations_registry.get_integration("google_primary"), MEMBER)
    assert st["status"] == "connected", st


# ---------------------------------------------------------------------------
# 4. The catalog names the account
# ---------------------------------------------------------------------------

def test_catalog_names_the_connected_account(client, app, env):
    from neo.core import connections
    _sign_in(client, app, MEMBER)
    p = connections.token_path(MEMBER, "google_personal")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"access_token": "x", "refresh_token": "r",
                             "expires_at": int(time.time()) + 3000,
                             "account": "member.work@school.example",
                             "scope": "openid email https://www.googleapis.com/auth/gmail.readonly"}))
    flag = connections.flag_path(MEMBER, "google_personal")
    if flag is not None:
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.touch()
    tiles = client.get("/api/connect/catalog").json()["apps"]
    connected = [t for t in tiles if t["connected"]]
    assert connected, tiles[:3]
    labels = [lbl for t in connected for lbl in t.get("account_labels", [])]
    assert "member.work@school.example" in labels, connected


# ---------------------------------------------------------------------------
# 5. The card's named address is the login_hint, and a mismatch is flagged
# ---------------------------------------------------------------------------

def test_connect_start_forwards_login_hint(client, app):
    _sign_in(client, app, MEMBER)
    _offline_metadata(app.state.oauth)
    r = client.get("/auth/google/connect/google_personal",
                   params={"login_hint": "member.personal@gmail.example"}, follow_redirects=False)
    assert r.status_code == 302
    assert "login_hint=member.personal%40gmail.example" in r.headers["location"]


def test_callback_flags_a_different_account_instead_of_binding(env):
    from neo.core import connections
    from neo.web.routes import auth as auth_routes
    req = SimpleNamespace(scope={"neo.connect_confirmed": True}, session={"user": {"email": MEMBER}},
                          app=SimpleNamespace(state=SimpleNamespace(store=None)))
    token = {"access_token": "a", "refresh_token": "r", "expires_in": 3600,
             "userinfo": {"email": "member.work@school.example"}}
    connect = {"slug": "google_personal", "user": MEMBER,
               "hint": "member.personal@gmail.example"}
    resp = asyncio.run(auth_routes._handle_google_connect(req, connect, token))
    body = resp.body.decode()
    assert resp.status_code == 409, body[:400]
    assert "member.personal@gmail.example" in body and "member.work@school.example" in body
    assert not connections.token_path(MEMBER, "google_personal").exists()
    # The same account the card named binds normally.
    token["userinfo"] = {"email": "member.personal@gmail.example"}
    connect = {"slug": "google_personal", "user": MEMBER, "hint": "member.personal@gmail.example"}
    resp = asyncio.run(auth_routes._handle_google_connect(req, connect, token))
    assert resp.status_code == 200, resp.body.decode()[:400]
    assert connections.token_path(MEMBER, "google_personal").exists()
