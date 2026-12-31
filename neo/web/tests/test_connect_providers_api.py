"""Connect sheet + provider setup APIs (slice 3).

Pins:
  * GET /api/connect/catalog is its own route (not swallowed by
    /api/connect/{app_id}), auth-gated, connected-first, filterable;
  * GET /api/connect/{app} carries plain-language ``access`` lines for a
    provider-owned app, plus ``provider_ready``;
  * /api/org/connect-providers is SUPER ADMIN only (401 anon, 403 member);
  * the client secret is WRITE-ONLY: it goes to the vault writer as the
    caller, and no response ever echoes it;
  * bad input is refused before anything is written;
  * a save rebuilds the sign-in clients so it applies without a restart.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

ADMIN = "alex@example.com"
MEMBER = "kendall.example@example.com"
SECRET = "s3cret-VALUE-never-echoed"
_JARGON = ("oauth", "scope", "token", "tenant", " api")


class _FakeOAuthClient:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    def create_client(self, name):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def env(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ADMIN},{MEMBER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use")
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    for n in ("MICROSOFT_CLIENT_ID", "MICROSOFT_CLIENT_SECRET", "MICROSOFT_TENANT_ID",
              "M365_OAUTH_CLIENT_PATH", "SLACK_CLIENT_ID", "SLACK_CLIENT_SECRET"):
        monkeypatch.delenv(n, raising=False)
    # The vault: an in-memory dict. upsert records the caller as owner.
    from neo.core import app_secrets
    vault: dict[str, str] = {}
    writes: list[tuple[str, str, str]] = []

    def fake_upsert(name, value, *, owner, url=""):
        writes.append((name, value, owner))
        vault[name] = value
        return "entry-1"
    monkeypatch.setattr(app_secrets, "get", lambda name: vault.get(name, ""))
    monkeypatch.setattr(app_secrets, "upsert", fake_upsert)
    # ms_app_secret has its own rotated-file/env chain; route it to the vault.
    from neo.core import ms_app_secret
    monkeypatch.setattr(ms_app_secret, "client_secret",
                        lambda *a, **k: vault.get("microsoft_app", ""))
    return {"vault": vault, "writes": writes}


@pytest.fixture
def app(env):
    import neo.web.app as m
    return m.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email, role=None):
    app.state.oauth = _FakeOAuth({"email": email, "name": email.split("@")[0]})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    if role:
        app.state.store.upsert_user(email, name=email.split("@")[0])
        app.state.store.set_user_role(email, role)


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------

def test_catalog_needs_sign_in(client):
    assert client.get("/api/connect/catalog").status_code == 401


def test_catalog_is_its_own_route_and_lists_apps(client, app):
    _login(client, app, MEMBER)
    r = client.get("/api/connect/catalog")
    assert r.status_code == 200, r.text
    body = r.json()
    assert "apps" in body and "methods" not in body  # not the ladder route
    ids = [t["id"] for t in body["apps"]]
    assert "microsoft365" in ids
    for t in body["apps"]:
        assert set(t) >= {"id", "name", "description", "icon", "connected", "accounts"}
    flags = [t["connected"] for t in body["apps"]]
    assert flags == sorted(flags, reverse=True), "connected tiles come first"


def test_catalog_puts_connected_apps_first(client, app, monkeypatch):
    from neo.core import integrations_registry
    rows = [{"slug": "clickup", "status": "disconnected"},
            {"slug": "zz_example", "display_name": "Zed Example", "status": "connected"}]
    monkeypatch.setattr(integrations_registry, "list_groups",
                        lambda *a, **k: {"rows": rows})
    _login(client, app, MEMBER)
    tiles = client.get("/api/connect/catalog").json()["apps"]
    assert tiles[0]["id"] == "zz_example" and tiles[0]["connected"] is True
    assert tiles[0]["accounts"] == 1
    assert all(not t["connected"] for t in tiles[1:])


def test_catalog_filters_by_query(client, app):
    _login(client, app, MEMBER)
    apps = client.get("/api/connect/catalog", params={"q": "  OUTLOOK "}).json()["apps"]
    assert [t["id"] for t in apps] == ["microsoft365"]
    assert client.get("/api/connect/catalog",
                      params={"q": "zzz-no-such-app"}).json()["apps"] == []


# ---------------------------------------------------------------------------
# Access lines on the describe call
# ---------------------------------------------------------------------------

def test_describe_carries_plain_access_for_microsoft(client, app):
    _login(client, app, MEMBER)
    body = client.get("/api/connect/microsoft365").json()
    assert body["provider"] == "microsoft"
    assert body["provider_ready"] is False  # nothing set up in this sandbox
    lines = body["access"]
    assert lines, body
    sentences = [ln["sentence"] for ln in lines]
    assert "Read, draft and organize your email" in sentences
    for s in sentences:
        if s.startswith("Other access: "):
            continue
        assert not any(j in f" {s.lower()}" for j in _JARGON), s
    assert body["capabilities"], "category copy is still there for the sheet"


def test_describe_access_follows_the_org_scope_override(client, app):
    from neo.core import org_config
    org_config.set("oauth_microsoft_scopes", "openid Mail.Read Weird.Custom")
    _login(client, app, MEMBER)
    sentences = [ln["sentence"] for ln in client.get("/api/connect/microsoft365").json()["access"]]
    assert sentences == ["Know who you are when you sign in", "Read your email",
                         "Other access: Weird.Custom"]


def test_describe_non_provider_app_has_empty_access(client, app):
    _login(client, app, MEMBER)
    body = client.get("/api/connect/clickup").json()
    assert body["provider"] is None and body["access"] == []


# ---------------------------------------------------------------------------
# Admin setup
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("method,path", [
    ("get", "/api/org/connect-providers"),
    ("get", "/api/org/connect-providers/microsoft"),
    ("put", "/api/org/connect-providers/microsoft"),
])
def test_admin_routes_need_sign_in(client, method, path):
    kw = {"json": {"values": {}}} if method == "put" else {}
    assert getattr(client, method)(path, **kw).status_code == 401


@pytest.mark.parametrize("role", [None, "member", "admin"])
def test_admin_routes_refuse_non_super_admins(client, app, env, role):
    _login(client, app, MEMBER, role=role)
    assert client.get("/api/org/connect-providers").status_code == 403
    assert client.get("/api/org/connect-providers/microsoft").status_code == 403
    r = client.put("/api/org/connect-providers/microsoft",
                   json={"values": {"oauth_microsoft_client_id": "evil"}, "secret": SECRET})
    assert r.status_code == 403
    assert env["writes"] == []
    from neo.core import org_config
    assert not org_config.get("oauth_microsoft_client_id")


def test_admin_get_shows_setup_without_secret(client, app, env):
    env["vault"]["microsoft_app"] = SECRET
    _login(client, app, ADMIN, role="super_admin")
    r = client.get("/api/org/connect-providers/microsoft")
    assert r.status_code == 200, r.text
    assert SECRET not in r.text
    body = r.json()
    assert body["redirect_uri"].endswith("/auth/microsoft/callback")
    assert any(body["redirect_uri"] in s for s in body["setup_steps"])
    sec = [f for f in body["fields"] if f["secret"]]
    assert sec and sec[0]["value"] == "" and sec[0]["is_set"] is True
    assert body["permissions"]
    lst = client.get("/api/org/connect-providers").json()["providers"]
    assert {p["id"] for p in lst} == {"microsoft", "google", "slack"}
    assert client.get("/api/org/connect-providers/nope").status_code == 404


def test_admin_put_saves_settings_and_secret_write_only(client, app, env):
    _login(client, app, ADMIN, role="super_admin")
    r = client.put("/api/org/connect-providers/microsoft", json={
        "values": {"oauth_microsoft_client_id": "11111111-2222-3333-4444-555555555555",
                   "oauth_microsoft_tenant": "contoso.onmicrosoft.com"},
        "secret": SECRET})
    assert r.status_code == 200, r.text
    assert SECRET not in r.text
    body = r.json()
    assert body["source"] == "settings" and body["configured"] is True
    assert body["ready"] is True
    assert body["tenant"] == "contoso.onmicrosoft.com"
    assert env["writes"] == [("microsoft_app", SECRET, ADMIN)]
    # The member's sheet now offers sign-in.
    _login(client, app, MEMBER)
    assert client.get("/api/connect/microsoft365").json()["provider_ready"] is True


def test_admin_put_rebuilds_signin_clients(client, app, env):
    _login(client, app, ADMIN, role="super_admin")
    r = client.put("/api/org/connect-providers/microsoft", json={
        "values": {"oauth_microsoft_client_id": "abc-123"}, "secret": SECRET})
    assert r.status_code == 200, r.text
    ms = app.state.oauth.create_client("microsoft")
    assert ms is not None and ms.client_id == "abc-123"


def test_admin_put_empty_value_reverts_to_env(client, app, env, monkeypatch):
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "env-client")
    _login(client, app, ADMIN, role="super_admin")
    client.put("/api/org/connect-providers/microsoft",
               json={"values": {"oauth_microsoft_client_id": "from-settings"}})
    body = client.put("/api/org/connect-providers/microsoft",
                      json={"values": {"oauth_microsoft_client_id": ""}}).json()
    assert body["client_id"] == "env-client" and body["source"] == "env"


@pytest.mark.parametrize("payload,field", [
    ({"values": {"oauth_google_client_id": "x"}}, None),          # other provider's key
    ({"values": {"public_base_url": "https://evil"}}, None),      # not a provider key
    ({"values": {"secret": "x"}}, None),                         # secret only via "secret"
    ({"values": {"oauth_microsoft_client_id": "has space"}}, "oauth_microsoft_client_id"),
    ({"values": {"oauth_microsoft_client_id": "<script>"}}, "oauth_microsoft_client_id"),
    ({"values": {"oauth_microsoft_tenant": "a/b"}}, "oauth_microsoft_tenant"),
    ({"values": {"oauth_microsoft_scopes": "Mail.Read <x>"}}, "oauth_microsoft_scopes"),
    ({"values": {}, "secret": "two words"}, "secret"),
    ({"values": []}, None),
])
def test_admin_put_refuses_bad_input_before_writing(client, app, env, payload, field):
    _login(client, app, ADMIN, role="super_admin")
    r = client.put("/api/org/connect-providers/microsoft", json=payload)
    assert r.status_code == 400, r.text
    if field:
        assert r.json().get("field") == field
    assert env["writes"] == []
    from neo.core import org_config
    assert not org_config.get("oauth_microsoft_client_id")
