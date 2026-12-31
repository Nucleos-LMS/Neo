"""An ordinary admin cannot remove a super admin, or take over or lock their
password sign-in. The caller's role is read from the database, not
the session. All rows are invented and live in a throwaway database."""
import pytest
from fastapi.testclient import TestClient

REAL = "boss@corp-a.example"
SUPER = "second@corp-a.example"
LEGACY = "legacy@corp-a.example"
ADMIN = "admin@corp-a.example"
MEMBER = "member@corp-a.example"
FIRST_PW = "invented-first-pass-1"


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "s.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use")
    monkeypatch.setenv("NEO_PRIMARY_USER", REAL)
    monkeypatch.setenv("ECHO_PRIMARY_USER", REAL)
    import neo.web.app as m
    a = m.create_app()
    s = a.state.store
    s.upsert_user(REAL, "Boss", "microsoft")
    for e, r in ((SUPER, "super_admin"), (LEGACY, "owner"),
                 (ADMIN, "admin"), (MEMBER, "member")):
        s.upsert_user(e, e, "microsoft")
        s.set_user_role(e, r)
    return a


@pytest.fixture
def as_user(app, monkeypatch):
    from neo.web.routes import org, password_auth

    def make(email, session_role=None):
        user = {"email": email, "role": session_role}
        for mod in (org, password_auth):
            monkeypatch.setattr(mod, "_user_from_session", lambda r: user)
        return TestClient(app, base_url="https://testserver")
    return make


# "super_admin" here is a session minted before the caller was demoted.
@pytest.mark.parametrize("session_role", [None, "admin", "super_admin"])
@pytest.mark.parametrize("target", [SUPER, LEGACY, SUPER.upper()])
def test_an_admin_cannot_remove_a_super_admin(app, as_user, target, session_role):
    r = as_user(ADMIN, session_role).delete(f"/api/org/members/{target}")
    assert app.state.store.get_user(target) is not None
    assert r.status_code == 403 and r.json()["error"] == "super_admin_required"


def test_an_admin_is_told_who_can_make_a_super_admin(app, as_user):
    """Without a sentence the page says "Something went wrong (403)"."""
    c = as_user(ADMIN)
    for r in (c.patch(f"/api/org/members/{MEMBER}", json={"role": "super_admin"}),
              c.patch(f"/api/org/members/{SUPER}", json={"role": "member"}),
              c.delete(f"/api/org/members/{SUPER}")):
        assert r.status_code == 403 and r.json()["error"] == "super_admin_required"
        assert r.json()["detail"].startswith("Only a super admin can do this.")
    assert app.state.store.get_user(MEMBER)["role"] == "member"


def test_a_super_admin_still_can_whatever_the_session_says(app, as_user):
    assert as_user(REAL, "member").delete(f"/api/org/members/{SUPER}").status_code == 200
    assert app.state.store.get_user(SUPER) is None


def test_an_admin_can_still_remove_members_and_admins(app, as_user):
    app.state.store.upsert_user("admin2@corp-a.example", "A2", "microsoft")
    app.state.store.set_user_role("admin2@corp-a.example", "admin")
    for e in (MEMBER, "admin2@corp-a.example"):
        assert as_user(ADMIN).delete(f"/api/org/members/{e}").status_code == 200
        assert app.state.store.get_user(e) is None


def test_an_admin_cannot_demote_or_re_invite_a_super_admin_down(app, as_user):
    c = as_user(ADMIN, "super_admin")
    assert c.patch(f"/api/org/members/{SUPER}", json={"role": "member"}).status_code == 403
    app.state.store.add_invited_user(SUPER, "guest")  # what POST /members calls
    assert app.state.store.get_user(SUPER)["role"] == "super_admin"


@pytest.mark.parametrize("target", [REAL, SUPER, LEGACY])
def test_an_admin_cannot_set_or_clear_a_super_admins_password(
        app, as_user, monkeypatch, target):
    from neo.core import passwords
    from neo.web.routes import password_auth
    monkeypatch.setattr(password_auth, "password_enabled", lambda s: True)
    db = app.state.store
    passwords.set_password(target, FIRST_PW, by=target, db=db)
    c = as_user(ADMIN, "super_admin")
    url = f"/api/org/users/{target}/password"
    for r in (c.post(url, json={"password": "invented-other-pass-2"}), c.delete(url)):
        assert r.status_code == 403 and r.json()["error"] == "super_admin_only"
    assert passwords.verify(target, FIRST_PW, db=db)
