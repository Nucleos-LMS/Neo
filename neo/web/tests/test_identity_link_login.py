"""One person = one user record, whichever login address they sign in with.

A super admin signed in on the phone with a second (personal)
Google address. The callback upserted a users row for the RAW address, so
that login was a fresh ``member``: Neo refused to change its own code for
them, and every task they created there was invisible from their real
account. The alias map already knew nothing about the address, and the
callback never consulted it anyway.

Pinned here:
  1. A login address aliased to a person signs in AS that person (email,
     id, role) and no second users row is created.
  2. A new address whose display name matches an existing user gets a LINK
     STEP; no row is written until the person picks.
  3. "Link it" + signing in with the existing account writes the alias, so
     the next sign-in on the new address is the existing user.
  4. "Separate account" creates the row (explicitly) and signs in as it.
  5. A signed-in user can link another login; a link never demotes a
     higher-role identity.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

OWNER = "owner@example.com"
SECOND = "owner.personal@example.org"
STRANGER = "someone@example.org"
ADMIN = "admin@example.com"


class _FakeOAuthClient:
    def __init__(self, box):
        self.box = box

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.box["u"])}


class _FakeOAuth:
    def __init__(self):
        self.box = {"u": {}}

    def create_client(self, name):
        return _FakeOAuthClient(self.box)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", ",".join([OWNER, SECOND, STRANGER, ADMIN, "pat.other@example.com"]))
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    # The JSON identity registry is deployment data: keep it out of the test.
    from neo.core import connections
    monkeypatch.setattr(connections, "canonical_user",
                        lambda email=None, **k: (email or "").strip().lower() or None)
    import neo.web.app as vulcan_app_mod
    a = vulcan_app_mod.create_app()
    a.state.oauth = _FakeOAuth()
    st = a.state.store
    st.upsert_user(OWNER, "Pat Example", "google")
    return a


def _role(store, email):
    row = store.get_user(email)
    return row and row.get("role")


def _force_role(store, email, role):
    with store._conn() as c:
        c.execute("UPDATE users SET role=? WHERE email=?", (role, email))


def _signin(app, client, email, name):
    app.state.oauth.box["u"] = {"email": email, "name": name}
    return client.get("/auth/google/callback?code=x", follow_redirects=False)


def _me(client):
    r = client.get("/api/me")
    assert r.status_code == 200, r.text
    return r.json()


def _client(app):
    return TestClient(app, base_url="https://testserver")


def test_an_aliased_login_signs_in_as_the_person_with_their_role(app):
    st = app.state.store
    _force_role(st, OWNER, "super_admin")
    st.add_alias(SECOND, OWNER, source="test")
    c = _client(app)
    r = _signin(app, c, SECOND, "Pat Example")
    assert r.status_code == 302 and r.headers["location"].startswith("/app")
    me = _me(c)
    assert me["email"] == OWNER
    assert me.get("role") in ("super_admin", "owner")
    assert st.get_user(SECOND) is None          # no second users row


def test_a_new_address_matching_an_existing_name_gets_a_link_step(app):
    st = app.state.store
    c = _client(app)
    r = _signin(app, c, SECOND, "Pat  example")
    assert r.status_code == 302 and r.headers["location"] == "/auth/link"
    assert st.get_user(SECOND) is None          # nothing written yet
    assert c.get("/api/me").status_code in (401, 403)
    page = c.get("/auth/link")
    assert page.status_code == 200
    assert SECOND in page.text and OWNER not in page.text   # no disclosure


def _nonce(page_text):
    return re.search(r'name="nonce" value="([^"]+)"', page_text).group(1)


def test_link_then_existing_signin_writes_the_alias(app):
    st = app.state.store
    _force_role(st, OWNER, "super_admin")
    c = _client(app)
    _signin(app, c, SECOND, "Pat Example")
    n = _nonce(c.get("/auth/link").text)
    r = c.post("/auth/link/choose", data={"nonce": n, "action": "link"},
               follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("/login")
    r = _signin(app, c, OWNER, "Pat Example")
    assert r.status_code == 302
    assert st.resolve_alias(SECOND) == OWNER
    # A fresh browser on the second address is now the person.
    c2 = _client(app)
    _signin(app, c2, SECOND, "Pat Example")
    assert _me(c2)["email"] == OWNER
    assert st.get_user(SECOND) is None


def test_choosing_separate_creates_the_account_explicitly(app):
    st = app.state.store
    c = _client(app)
    _signin(app, c, SECOND, "Pat Example")
    n = _nonce(c.get("/auth/link").text)
    r = c.post("/auth/link/choose", data={"nonce": n, "action": "separate"},
               follow_redirects=False)
    assert r.status_code == 302
    assert _me(c)["email"] == SECOND
    assert _role(st, SECOND) == "member"
    assert st.resolve_alias(SECOND) is None


@pytest.mark.parametrize("action,who", [("separate", SECOND), ("link", OWNER)])
def test_the_link_step_inside_the_phone_apps_sheet(app, action, who):
    """The answer still goes to the app that began, on this attempt's own
    address, from a page that names the account."""
    web, sheet = _client(app), _client(app)
    sheet.headers["user-agent"] = "Mozilla/5.0 (iPhone) Safari"
    begun = web.post("/auth/native/begin", headers={"X-Neo-App-Return": "1"}).json()
    sheet.get(f"/auth/google/native-start?n={begun['nonce']}", follow_redirects=False)
    assert _signin(app, sheet, SECOND, "Pat Example").headers["location"] == "/auth/link"
    r = sheet.post("/auth/link/choose", follow_redirects=False,
                   data={"nonce": _nonce(sheet.get("/auth/link").text), "action": action})
    if action == "link":
        r = _signin(app, sheet, OWNER, "Pat Example")
    assert r.status_code == 200 and f"<b>{who}</b>" in r.text
    code = re.search(f'href="{begun["callback_scheme"]}://auth/complete[?]code=([^&"]+)&amp;iss=', r.text).group(1)
    assert sheet.get("/api/me").status_code in (401, 403)
    web.get(f"/auth/native/redeem?code={code}", follow_redirects=False)
    assert _me(web)["email"] == who


def test_choose_without_the_page_nonce_is_refused(app):
    st = app.state.store
    c = _client(app)
    _signin(app, c, SECOND, "Pat Example")
    c.get("/auth/link")
    r = c.post("/auth/link/choose", data={"nonce": "forged", "action": "separate"},
               follow_redirects=False)
    assert r.headers["location"].startswith("/login")
    assert st.get_user(SECOND) is None


def test_an_unrelated_new_person_signs_in_normally(app):
    c = _client(app)
    r = _signin(app, c, STRANGER, "Robin Other")
    assert r.headers["location"].startswith("/app")
    assert _me(c)["email"] == STRANGER


def test_a_same_name_coworker_on_the_same_domain_is_not_asked_to_link(app):
    c = _client(app)
    r = _signin(app, c, "pat.other@example.com", "Pat Example")
    assert r.headers["location"].startswith("/app")
    assert _me(c)["email"] == "pat.other@example.com"


def test_a_guest_with_the_same_name_never_triggers_the_link_step(app):
    st = app.state.store
    _force_role(st, OWNER, "guest")
    c = _client(app)
    r = _signin(app, c, SECOND, "Pat Example")
    assert r.headers["location"].startswith("/app")


def test_signed_in_user_links_another_login(app):
    st = app.state.store
    c = _client(app)
    _signin(app, c, OWNER, "Pat Example")
    r = c.post("/auth/link/start", json={"provider": "google"})
    assert r.status_code == 200 and r.json()["ok"]
    _signin(app, c, STRANGER, "Robin Other")
    assert st.resolve_alias(STRANGER) == OWNER
    assert _me(c)["email"] == OWNER


def test_link_start_needs_a_session(app):
    assert _client(app).post("/auth/link/start", json={}).status_code == 401


def test_a_link_never_demotes_a_higher_role_identity(app):
    st = app.state.store
    st.upsert_user(ADMIN, "Admin Person", "google")
    _force_role(st, ADMIN, "super_admin")
    _force_role(st, OWNER, "member")
    c = _client(app)
    _signin(app, c, OWNER, "Pat Example")
    c.post("/auth/link/start", json={"provider": "google"})
    _signin(app, c, ADMIN, "Admin Person")
    assert st.resolve_alias(ADMIN) is None
    assert _me(c)["email"] == ADMIN


def test_an_expired_intent_links_nothing(app, monkeypatch):
    from neo.web import identity_link
    st = app.state.store
    c = _client(app)
    _signin(app, c, OWNER, "Pat Example")
    c.post("/auth/link/start", json={"provider": "google"})
    monkeypatch.setattr(identity_link, "INTENT_TTL", -1)
    _signin(app, c, STRANGER, "Robin Other")
    assert st.resolve_alias(STRANGER) is None


def test_google_token_of_a_linked_login_goes_to_the_person_as_that_account(monkeypatch, tmp_path):
    from neo.web.routes import auth
    seen = {}

    class _C:
        @staticmethod
        def is_primary(u):
            return False

        @staticmethod
        def token_path(user, slug, account=None):
            seen.update(user=user, slug=slug, account=account)
            return tmp_path / "t.json"

    monkeypatch.setattr(auth, "_connections", lambda: _C)
    auth._persist_google_token({"access_token": "a"}, SECOND, person=OWNER)
    assert seen == {"user": OWNER, "slug": "google_primary", "account": SECOND}


@pytest.mark.parametrize("claim", [False, "false", None])
def test_google_did_not_check_the_address_so_it_names_nobody(app, claim):
    c = _client(app)
    app.state.oauth.box["u"] = {"email": OWNER, "name": "Pat Example", "email_verified": claim}
    r = c.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 403
    assert not (c.get("/api/me").json() or {}).get("email")
