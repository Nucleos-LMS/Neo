"""Only an administrator may connect, replace, pause or disconnect a connection
the whole organization uses. Being signed in is enough for your own only."""
import json
import os
import sys
from pathlib import Path

import pytest
from starlette.responses import RedirectResponse
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import connections, integrations_registry as reg  # noqa: E402
from neo.web.app import create_app  # noqa: E402

SUPER = "alex@example.com"
MEMBER = "sam.member@example.com"
ORG_SLUGS = sorted(i.slug for i in reg.REGISTRY if i.identity_mode == "org")


class _Client:
    def __init__(self, email):
        self.email = email

    async def authorize_access_token(self, request):
        return {"userinfo": {"email": self.email, "name": "x"}}

    async def authorize_redirect(self, request, redirect_uri, **kw):
        return RedirectResponse("https://accounts.example.com/", status_code=302)


class _OAuth:
    def __init__(self, email):
        self.email = email

    def create_client(self, name):
        return _Client(self.email)


@pytest.fixture
def creds(monkeypatch, tmp_path):
    d = tmp_path / "creds"
    d.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(d))
    monkeypatch.setattr(connections, "_primary", lambda: SUPER)
    return d


@pytest.fixture
def app(monkeypatch, tmp_path, creds):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "gate.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{SUPER},{MEMBER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use")
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    return create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email, role):
    app.state.oauth = _OAuth(email)
    assert client.get("/auth/google/callback?code=x",
                      follow_redirects=False).status_code == 302
    app.state.store.upsert_user(email, name="x")
    app.state.store.set_user_role(email, role)


def _member(client, app):
    _login(client, app, SUPER, "super_admin")
    client.cookies.clear()
    _login(client, app, MEMBER, "member")


def _org_file(slug):
    p = connections.token_path(SUPER, slug)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"access_token": "org-stand-in"}))
    return p


def _snapshot(creds):
    return {str(p.relative_to(creds)): p.read_bytes()
            for p in creds.rglob("*") if p.is_file()}


# --- buttons on the Integrations page ---------------------------------------

def test_member_cannot_change_an_org_connection(client, app, creds):
    # one app for every case: building it is the slow part
    _member(client, app)
    for slug in ORG_SLUGS:
        _org_file(slug)
    before = _snapshot(creds)
    wrong = []
    for slug in ORG_SLUGS:
        for action in ("refresh", "disconnect", "pause", "enable", "key"):
            r = client.post(f"/api/integrations/{slug}/{action}",
                            json={"api_key": "stand-in-key-123456"})
            if r.status_code != 403 or "administrator" not in r.json()["error"]:
                wrong.append((slug, action, r.status_code))
    assert ORG_SLUGS and not wrong
    assert _snapshot(creds) == before


def test_administrator_disconnects_the_organizations_file(client, app, creds):
    _login(client, app, SUPER, "super_admin")
    p = _org_file("github")
    assert client.post("/api/integrations/github/disconnect").status_code == 200
    assert not p.exists()


def test_a_second_administrator_acts_on_the_org_file_too(client, app, creds):
    _login(client, app, SUPER, "super_admin")
    client.cookies.clear()
    _login(client, app, MEMBER, "super_admin")
    p = _org_file("github")
    assert client.post("/api/integrations/github/disconnect").status_code == 200
    assert not p.exists()


def test_a_demoted_first_user_cannot_drop_what_everybody_borrows(client, app, creds):
    _login(client, app, SUPER, "member")
    p = _org_file("clickup")
    assert client.post("/api/integrations/clickup/disconnect").status_code == 403
    assert p.exists()


def test_member_still_manages_their_own_connection(client, app, creds):
    _member(client, app)
    shared = _org_file("clickup")
    own = connections.token_path(MEMBER, "clickup")
    own.parent.mkdir(parents=True, exist_ok=True)
    own.write_text("{}")
    assert client.post("/api/integrations/clickup/disconnect").status_code == 200
    assert not own.exists() and shared.exists()


def test_member_sees_no_buttons_on_an_org_row(client, app, creds):
    _member(client, app)
    rows = {r["slug"]: r for r in client.get("/api/integrations").json()["rows"]}
    for slug in ORG_SLUGS:
        if slug in rows:
            assert rows[slug]["actions"] == [] and rows[slug]["org_managed"], slug


def test_an_unreadable_role_is_a_no(client, app, creds, monkeypatch):
    from neo.core import workspace_guard
    _login(client, app, SUPER, "super_admin")
    p = _org_file("github")

    def boom(*a, **k):
        raise RuntimeError("db is locked")
    monkeypatch.setattr(workspace_guard, "requester_is_super_admin", boom)
    assert client.post("/api/integrations/github/disconnect").status_code == 403
    assert p.exists()


# --- the old form pages -----------------------------------------------------

def test_member_cannot_use_the_form_either(client, app, creds):
    import re
    _member(client, app)
    p = _org_file("github")
    page = client.get("/integrations").text
    m = re.search(r'name="csrf_token" value="([^"]+)"', page)
    token = m.group(1) if m else "none"
    before = _snapshot(creds)
    for action in ("refresh", "disconnect", "pause", "enable"):
        r = client.post(f"/integrations/github/{action}",
                        data={"csrf_token": token}, follow_redirects=False)
        assert m and r.status_code == 403, (action, r.status_code)
    assert p.exists() and _snapshot(creds) == before


# --- sign-ins ---------------------------------------------------------------

def test_member_cannot_sign_the_org_in(client, app, creds, monkeypatch):
    from neo.domain.app_plugins.readai import connect as readai
    called = []
    monkeypatch.setattr(readai, "_ensure_client",
                        lambda *a, **k: called.append(1))
    _member(client, app)
    before = _snapshot(creds)
    wrong = []
    for path in ("/auth/github/start", "/auth/github/callback?code=c&state=s",
                 "/auth/readai/start", "/auth/readai/start?reregister=1",
                 "/auth/readai/callback?code=c&state=s"):
        r = client.get(path, follow_redirects=False)
        if r.status_code != 403 or "administrator" not in r.text:
            wrong.append((path, r.status_code))
    assert not wrong and not called
    assert _snapshot(creds) == before


@pytest.mark.parametrize("name", ["salesforce", "notion"])
def test_a_resolver_error_never_lands_in_the_shared_file(name, monkeypatch, creds):
    import importlib
    mod = importlib.import_module(f"neo.domain.app_plugins.{name}.connect" if name == "salesforce" else f"neo.web.routes.{name}")
    for v in ("TOKEN", "FLAG"):
        monkeypatch.delenv(f"{name.upper()}_{v}_PATH", raising=False)

    class Broken:
        def token_path(self, *a):
            raise OSError("unreadable")
        flag_path = token_path
    monkeypatch.setattr(mod, "_connections", lambda: Broken())
    with pytest.raises(OSError):
        mod._token_out_path(MEMBER)


def test_single_user_mode_still_refuses_a_known_member(client, app, monkeypatch):
    """The mode may have been on before: the role a row holds still counts."""
    from types import SimpleNamespace
    from neo.web import org_connection_gate as gate
    monkeypatch.delenv("VULCAN_MULTI_USER")
    store = getattr(app.state.store, "_base", app.state.store)
    ask = SimpleNamespace(app=app)
    assert gate.is_administrator(ask, "nobody-has-a-row@example.com") is True
    store.upsert_user(MEMBER)
    for role, may in (("member", False), ("admin", False), ("guest", False), ("super_admin", True)):
        store.set_user_role(MEMBER, role)
        assert gate.is_administrator(ask, MEMBER) is may, role

    def broken(_email):
        raise OSError("no database")
    monkeypatch.setattr(type(store), "get_user", lambda self, e: broken(e))
    assert gate.is_administrator(ask, MEMBER) is False
