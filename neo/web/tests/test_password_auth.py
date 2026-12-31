"""Password sign-in: hashing, member-only verify, rate limits, admin reset,
and the org-setting gate (Neo onboarding, contract decision 7)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import org_config as oc  # noqa: E402
from neo.core import passwords as pw  # noqa: E402

ADMIN = "boss@example.net"
MEMBER = "pat@example.net"
GOOD = "correct horse battery"


@pytest.fixture(autouse=True)
def _fresh_limiters():
    for lim in (pw.EMAIL_LIMITER, pw.ADDR_LIMITER):
        lim._hits.clear()
    yield
    for lim in (pw.EMAIL_LIMITER, pw.ADDR_LIMITER):
        lim._hits.clear()


# ---------------------------------------------------------------- hashing

def test_scrypt_hash_roundtrip_and_salted():
    h1 = pw.hash_password(GOOD, scheme="scrypt")
    h2 = pw.hash_password(GOOD, scheme="scrypt")
    assert h1.startswith("scrypt$") and h1 != h2
    assert GOOD not in h1
    assert pw.verify_hash(GOOD, h1)
    assert not pw.verify_hash(GOOD + "x", h1)
    assert not pw.verify_hash(GOOD, "scrypt$garbage")
    assert not pw.verify_hash(GOOD, "")


def test_policy():
    with pytest.raises(pw.PasswordError):
        pw.hash_password("short")
    with pytest.raises(pw.PasswordError):
        pw.hash_password("x" * (pw.MAX_LENGTH + 1))


def test_rate_limiter_window():
    lim = pw.RateLimiter(limit=3, window=10)
    for t in range(3):
        assert not lim.blocked("k", now=t)
        lim.fail("k", now=t)
    assert lim.blocked("k", now=3)
    assert lim.retry_after("k", now=3) >= 1
    assert not lim.blocked("k", now=20)          # window slid past
    lim.fail("k", now=21)
    lim.clear("k")
    assert not lim.blocked("k", now=21)


# ---------------------------------------------------------------- app

@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "pw.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.delenv("ECHO_PRIMARY_USER", raising=False)
    monkeypatch.delenv("VULCAN_ALLOWED_EMAILS", raising=False)
    monkeypatch.delenv("VULCAN_ALLOWED_DOMAINS", raising=False)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use")
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_CLIENT_ID", raising=False)
    import neo.web.app as m
    a = m.create_app()
    s = a.state.store
    for email, role in ((ADMIN, "super_admin"), (MEMBER, "member")):
        s.upsert_user(email, email.split("@")[0], "invite")
        s.set_user_role(email, role)
    return a


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


def _signin(client, email, password, **kw):
    return client.post("/auth/password/login",
                       json={"email": email, "password": password}, **kw)


def test_fresh_instance_has_no_company_identity(app):
    # Brand-new DB: classified fresh, nobody seeded as owner, no domains.
    assert oc.install_kind(db=app.state.store) == "fresh"
    emails = {u["email"] for u in app.state.store.list_users()}
    assert emails == {ADMIN, MEMBER}
    assert oc.allowed_email_domains(db=app.state.store) == set()


def test_login_page_is_password_only_without_oauth(client):
    r = client.get("/login")
    assert r.status_code == 200
    assert 'action="/auth/password/login"' in r.text
    assert "/auth/google/login" not in r.text
    assert "/auth/microsoft/login" not in r.text
    assert "nucleos" not in r.text.lower()


def test_password_login_success_sets_session(client, app):
    pw.set_password(MEMBER, GOOD, by=ADMIN, db=app.state.store)
    r = _signin(client, MEMBER, GOOD)
    assert r.status_code == 200, r.text
    assert r.json()["ok"] and r.json()["user"]["email"] == MEMBER
    me = client.get("/api/me")
    assert me.status_code == 200
    assert MEMBER in me.text


def test_form_login_redirects_and_honours_safe_next(client, app):
    pw.set_password(MEMBER, GOOD, db=app.state.store)
    r = client.post("/auth/password/login",
                    data={"email": MEMBER, "password": GOOD, "next": "//evil.com"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/app/"


def test_wrong_password_and_unknown_email_look_the_same(client, app):
    pw.set_password(MEMBER, GOOD, db=app.state.store)
    a = _signin(client, MEMBER, "wrong password!!")
    b = _signin(client, "nobody@example.net", GOOD)
    assert a.status_code == b.status_code == 401
    assert a.json() == b.json()


def test_removed_member_cannot_sign_in(client, app):
    pw.set_password(MEMBER, GOOD, db=app.state.store)
    app.state.store.remove_user(MEMBER)
    assert _signin(client, MEMBER, GOOD).status_code == 401


def test_rate_limit_per_email(client, app):
    pw.set_password(MEMBER, GOOD, db=app.state.store)
    for _ in range(pw.EMAIL_LIMITER.limit):
        assert _signin(client, MEMBER, "wrong password!!").status_code == 401
    r = _signin(client, MEMBER, GOOD)          # even the RIGHT password
    assert r.status_code == 429
    assert int(r.headers["retry-after"]) >= 1


def test_disabled_org_setting_removes_the_surface(client, app):
    pw.set_password(MEMBER, GOOD, db=app.state.store)
    oc.set("auth_password_enabled", False, db=app.state.store)
    assert _signin(client, MEMBER, GOOD).status_code == 404
    assert 'action="/auth/password/login"' not in client.get("/login").text


def test_admin_reset_returns_temp_once_and_forces_change(client, app):
    pw.set_password(ADMIN, GOOD, db=app.state.store)
    assert _signin(client, ADMIN, GOOD).status_code == 200
    r = client.post(f"/api/org/users/{MEMBER}/password")
    assert r.status_code == 200, r.text
    temp = r.json()["temporary_password"]
    assert r.json()["must_change"] is True
    assert pw.verify(MEMBER, temp, db=app.state.store)
    assert pw.must_change(MEMBER, db=app.state.store)
    # set an explicit one; no temp echoed back
    r = client.post(f"/api/org/users/{MEMBER}/password", json={"password": GOOD + "2"})
    assert "temporary_password" not in r.json()
    assert client.delete(f"/api/org/users/{MEMBER}/password").json()["removed"]
    assert not pw.has_password(MEMBER, db=app.state.store)
    assert client.post("/api/org/users/ghost@example.net/password").status_code == 404


def test_member_cannot_reset_and_admin_cannot_reset_super(client, app):
    pw.set_password(MEMBER, GOOD, db=app.state.store)
    assert _signin(client, MEMBER, GOOD).status_code == 200
    assert client.post(f"/api/org/users/{ADMIN}/password").status_code == 403
    app.state.store.set_user_role(MEMBER, "admin")
    assert client.post(f"/api/org/users/{ADMIN}/password").status_code == 403


def test_self_change_requires_current(client, app):
    pw.set_password(MEMBER, GOOD, db=app.state.store)
    assert _signin(client, MEMBER, GOOD).status_code == 200
    r = client.post("/api/me/password", json={"current": "nope nope nope", "new": "brand new password"})
    assert r.status_code == 403
    r = client.post("/api/me/password", json={"current": GOOD, "new": "short"})
    assert r.status_code == 400
    r = client.post("/api/me/password", json={"current": GOOD, "new": "brand new password"})
    assert r.status_code == 200
    assert pw.verify(MEMBER, "brand new password", db=app.state.store)


def test_provider_login_refused_when_org_turns_it_off(client, app, monkeypatch):
    oc.set("auth_google_enabled", False, db=app.state.store)
    r = client.get("/auth/google/login", follow_redirects=False)
    assert r.status_code == 404


def test_lockout_is_per_address_not_global(app):
    """Failures from one address must not lock the account out
    for its owner on another address (the per-email key let anyone hold a
    user's password login in 429)."""
    pw.set_password(MEMBER, GOOD, db=app.state.store)
    attacker = TestClient(app, base_url="https://testserver", client=("203.0.113.9", 4000))
    owner = TestClient(app, base_url="https://testserver", client=("198.51.100.7", 4000))
    for _ in range(pw.EMAIL_LIMITER.limit):
        assert _signin(attacker, MEMBER, "wrong password!!").status_code == 401
    assert _signin(attacker, MEMBER, GOOD).status_code == 429   # sprayer is held
    assert _signin(owner, MEMBER, GOOD).status_code == 200      # owner is not


@pytest.mark.parametrize("origin", ["https://evil.test", "null"])
def test_another_site_cannot_sign_this_browser_in(client, app, origin):
    """Else what the person connects next is kept in the attacker's account."""
    pw.set_password(MEMBER, GOOD, db=app.state.store)
    form = {"email": MEMBER, "password": GOOD, "next": "/auth/google/connect/x"}
    r = client.post("/auth/password/login", data=form, headers={"Origin": origin}, follow_redirects=False)
    assert r.status_code == 403 and "set-cookie" not in r.headers
    r = client.post("/auth/code/verify", data=form, headers={"Origin": origin}, follow_redirects=False)
    assert r.status_code == 403 and "set-cookie" not in r.headers
    r = client.post("/auth/password/login", data=form, headers={"Origin": "https://testserver"}, follow_redirects=False)
    assert r.status_code == 303
