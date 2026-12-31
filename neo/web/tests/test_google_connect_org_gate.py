"""ORG Google connect targets are super-admin only.

/auth/google/connect/<slug> used to ask one question: are you signed in?
That is the right question for a PER-USER target, whose token lands in the
consenting person's own namespace. It is the wrong question for an ORG
target, which writes one flat credential the whole deployment reads: a member's
connect must not repoint an org account (a shared YouTube channel, or
google_admin with its Workspace directory + licence manager) at their own.

What must not regress:
  - classification: per_user OR expected_account => open; anything else is an
    org slot, including a target that declares neither (fail closed)
  - the start route refuses a member BEFORE Google is involved, and lets a
    super admin through
  - the callback refuses too, because the callback is what writes the file,
    and it is reachable without the start route
  - a refused connect leaves the existing credential byte-identical
  - per-user and account-pinned targets stay open to everyone
  - multi-user OFF (no role rows exist at all) is exempt, not locked out
  - whoever STARTED the handshake is who finishes it
"""
import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.responses import RedirectResponse
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.web.app import create_app  # noqa: E402
from neo.web.routes import auth as auth_routes  # noqa: E402

from . import _secondary_identity as ex  # noqa: E402

SUPER = "alex@example.com"
MEMBER = "sam.member@example.com"
ORG_SLUG = "google_youtube"


# --- fakes ------------------------------------------------------------------

class _FakeOAuthClient:
    def __init__(self, userinfo, recorder):
        self.userinfo = userinfo
        self.recorder = recorder

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}

    async def authorize_redirect(self, request, redirect_uri, **kw):
        self.recorder.append({"redirect_uri": redirect_uri, **kw})
        return RedirectResponse("https://accounts.google.com/o/oauth2/v2/auth",
                                status_code=302)


class _FakeOAuth:
    def __init__(self, userinfo):
        self.userinfo = userinfo
        self.calls: list[dict] = []

    def create_client(self, name):
        return _FakeOAuthClient(self.userinfo, self.calls)


@pytest.fixture
def creds(monkeypatch, tmp_path):
    d = tmp_path / "creds"
    d.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(d))
    return d


@pytest.fixture
def app(monkeypatch, tmp_path, creds):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "connect-gate.db"))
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
    app.state.oauth = _FakeOAuth({"email": email, "name": email.split("@")[0]})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    app.state.store.upsert_user(email, name=email.split("@")[0])
    app.state.store.set_user_role(email, role)


# --- classification ---------------------------------------------------------

def test_shipped_targets_are_classified_as_intended(monkeypatch):
    ex.install(monkeypatch, auth_routes)
    t = auth_routes.GOOGLE_CONNECT_TARGETS
    org = {s for s, cfg in t.items()
           if auth_routes._connect_target_is_org_scoped(cfg)}
    assert "google_youtube" in org      # one channel for the whole company
    assert "google_admin" in org        # Workspace super-admin grant
    assert "google_personal" not in org             # per_user namespace
    assert ex.SLUG not in org                       # pinned by expected_account


def test_a_target_declaring_neither_guard_is_gated_by_default():
    """Forgetting to declare must fail CLOSED. A future target added with
    just a scope list is an org slot until someone says otherwise."""
    assert auth_routes._connect_target_is_org_scoped({"scopes": ["openid"]})
    assert not auth_routes._connect_target_is_org_scoped({"per_user": True})
    assert not auth_routes._connect_target_is_org_scoped(
        {"expected_account": "someone@gmail.com"})
    # blank is not a guard
    assert auth_routes._connect_target_is_org_scoped({"expected_account": "  "})


# --- the start route --------------------------------------------------------

def test_member_cannot_start_an_org_connect(client, app):
    _login(client, app, MEMBER, role="member")
    r = client.get(f"/auth/google/connect/{ORG_SLUG}", follow_redirects=False)
    assert r.status_code == 403
    assert b"org-wide" in r.content
    # and we never sent them to Google: no consent screen, no live grant left
    # dangling on their account for a connection we were going to reject.
    assert app.state.oauth.calls == []
    assert "google_connect" not in client.cookies.get("session", "")


def test_admin_is_not_enough_for_an_org_connect(client, app):
    """The gate is SUPER admin — plain 'admin' manages people, not the org's
    shared credentials."""
    _login(client, app, MEMBER, role="admin")
    r = client.get(f"/auth/google/connect/{ORG_SLUG}", follow_redirects=False)
    assert r.status_code == 403


def test_super_admin_starts_the_org_connect_normally(client, app):
    _login(client, app, SUPER, role="super_admin")
    r = client.get(f"/auth/google/connect/{ORG_SLUG}", follow_redirects=False)
    assert r.status_code == 302
    assert "accounts.google.com" in r.headers["location"]
    assert len(app.state.oauth.calls) == 1
    asked = app.state.oauth.calls[0]
    # the real API scopes still go out, with offline access
    assert "youtube.upload" in asked["scope"]
    assert asked["access_type"] == "offline"


def test_member_may_still_connect_their_own_google(client, app):
    """The gate must not cost a member the per-user connection."""
    _login(client, app, MEMBER, role="member")
    r = client.get("/auth/google/connect/google_personal", follow_redirects=False)
    assert r.status_code == 302
    assert "accounts.google.com" in r.headers["location"]


def test_member_may_connect_an_account_pinned_target(client, app, monkeypatch):
    """expected_account already refuses anything but the one address, which
    is the guard this change generalizes — it stays open."""
    ex.install(monkeypatch, auth_routes)
    _login(client, app, MEMBER, role="member")
    r = client.get(f"/auth/google/connect/{ex.SLUG}",
                   follow_redirects=False)
    assert r.status_code == 302


def test_single_user_deployment_is_exempt(client, app, monkeypatch):
    """Multi-user OFF: VULCAN_ALLOWED_EMAILS is the whole roster and no role
    rows exist, so a role check would lock the operator out of their own
    org connections rather than protect anything."""
    _login(client, app, MEMBER, role="member")
    monkeypatch.setenv("VULCAN_MULTI_USER", "")
    # A stored role counts here too ...
    r = client.get(f"/auth/google/connect/{ORG_SLUG}", follow_redirects=False)
    assert r.status_code == 403 and app.state.oauth.calls == []
    # ... and with no stored role, being on the list is enough.
    store = app.state.store
    monkeypatch.setattr(type(getattr(store, "_base", store)), "get_user", lambda *a, **k: None)
    r = client.get(f"/auth/google/connect/{ORG_SLUG}", follow_redirects=False)
    assert r.status_code == 302


# --- the callback (the line that actually writes) ---------------------------

def _request(app, email, **session):
    return SimpleNamespace(
        scope={"neo.connect_confirmed": True}, app=app, session={"user": {"email": email}, **session},
    )


def _token(email="someone@gmail.com"):
    return {
        "access_token": "at-new", "refresh_token": "rt-new",
        "token_type": "Bearer", "expires_in": 3600,
        "userinfo": {"email": email},
    }


def _connect(request, state, token):
    return asyncio.run(auth_routes._handle_google_connect(request, state, token))


def test_callback_refuses_a_member_and_leaves_the_slot_untouched(app, creds):
    """The start route is reachable-around; the callback is what writes."""
    app.state.store.upsert_user(MEMBER, name="sam")
    app.state.store.set_user_role(MEMBER, "member")
    slot = creds / "oauth_tokens_youtube.json"
    slot.write_text(json.dumps({"access_token": "ORIGINAL",
                                "refresh_token": "ORIGINAL-R"}))
    before = slot.read_bytes()

    resp = _connect(_request(app, MEMBER),
                    {"slug": ORG_SLUG, "user": MEMBER}, _token())

    assert resp.status_code == 400
    assert b"super admin" in resp.body
    assert slot.read_bytes() == before, "org credential must be byte-identical"


def test_callback_writes_for_a_super_admin(app, creds):
    app.state.store.upsert_user(SUPER, name="alex")
    app.state.store.set_user_role(SUPER, "super_admin")

    resp = _connect(_request(app, SUPER),
                    {"slug": ORG_SLUG, "user": SUPER},
                    _token("channel-owner@example.com"))

    assert resp.status_code == 200, resp.body
    blob = json.loads((creds / "oauth_tokens_youtube.json").read_text())
    assert blob["access_token"] == "at-new"
    assert blob["account"] == "channel-owner@example.com"


def test_callback_refuses_when_someone_else_finished_the_handshake(app, creds):
    """A super admin starts it, a member's session completes it: the grant
    must not be laundered through the super admin's start."""
    app.state.store.upsert_user(SUPER, name="alex")
    app.state.store.set_user_role(SUPER, "super_admin")
    app.state.store.upsert_user(MEMBER, name="sam")
    app.state.store.set_user_role(MEMBER, "member")

    resp = _connect(_request(app, MEMBER),
                    {"slug": ORG_SLUG, "user": SUPER}, _token())

    assert resp.status_code == 400
    assert not (creds / "oauth_tokens_youtube.json").exists()


def test_callback_denies_when_the_role_cannot_be_read(creds, monkeypatch):
    """No store to ask => no proof of authority => refuse. A role check that
    fails open is not a gate."""
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")   # never read from ambient env
    broken = SimpleNamespace(state=SimpleNamespace())  # no .store
    request = SimpleNamespace(scope={"neo.connect_confirmed": True}, app=broken, session={"user": {"email": SUPER}})

    resp = _connect(request, {"slug": ORG_SLUG, "user": SUPER}, _token())

    assert resp.status_code == 400
    assert not (creds / "oauth_tokens_youtube.json").exists()


def test_callback_still_serves_the_per_user_target(app, creds):
    """google_personal has no role gate and must keep landing in the
    consenting member's own namespace."""
    app.state.store.upsert_user(MEMBER, name="sam")
    app.state.store.set_user_role(MEMBER, "member")

    resp = _connect(_request(app, MEMBER),
                    {"slug": "google_personal", "user": MEMBER},
                    _token("sam.personal@example.com"))

    assert resp.status_code == 200, resp.body
    assert (creds / "users" / MEMBER / "google_personal_token.json").exists()
