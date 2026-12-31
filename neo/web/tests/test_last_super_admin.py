"""The members page never leaves an organization without a super admin.

Removing or demoting the last one is refused with a plain reason, also when
two super admins act on each other at the same moment. Real sign-ins against
the real app; every address is invented."""
import threading

import pytest
from starlette.testclient import TestClient

from neo.core import passwords as pw

ANN, BEN, MAY = "ann@corp-a.example", "ben@corp-a.example", "may@corp-a.example"
GOOD = "correct horse battery"


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "s.db"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use")
    # No primary user is configured, so no row is protected as the primary.
    for k in ("NEO_PRIMARY_USER", "ECHO_PRIMARY_USER", "VULCAN_ALLOWED_EMAILS",
              "VULCAN_ALLOWED_DOMAINS"):
        monkeypatch.delenv(k, raising=False)
    for lim in (pw.EMAIL_LIMITER, pw.ADDR_LIMITER):
        lim._hits.clear()
    import neo.web.app as m
    a = m.create_app()
    s = a.state.store
    for email, role in ((ANN, "super_admin"), (MAY, "member")):
        s.upsert_user(email, email.split("@")[0], "invite")
        s.set_user_role(email, role)
        pw.set_password(email, GOOD, db=s)
    return a


def _second(app, role="super_admin", signed_in=True):
    s = app.state.store
    if signed_in:
        s.upsert_user(BEN, "ben", "invite")
        pw.set_password(BEN, GOOD, db=s)
    else:
        s.add_invited_user(BEN, "member", allow_external_elevated=True)
    s.set_user_role(BEN, role)


def _in(app, email):
    c = TestClient(app, base_url="https://testserver")
    r = c.post("/auth/password/login", json={"email": email, "password": GOOD})
    assert r.status_code == 200, r.text
    return c


def _supers(app):
    return {u["email"] for u in app.state.store.list_users()
            if u["role"] in ("super_admin", "owner")}


def _refused(r):
    assert r.status_code == 409, r.text
    assert r.json()["error"] == "last_super_admin"
    assert "only super admin" in r.json()["detail"]


def test_the_last_super_admin_cannot_be_removed(app):
    c = _in(app, ANN)
    _refused(c.delete(f"/api/org/members/{ANN}"))
    assert ANN in _supers(app)
    # Nothing was cut: still signed in here, and the password still works.
    assert c.get("/api/me").status_code == 200
    _in(app, ANN)


@pytest.mark.parametrize("role", ["admin", "member", "guest"])
def test_the_last_super_admin_cannot_be_demoted(app, role):
    _refused(_in(app, ANN).patch(f"/api/org/members/{ANN}", json={"role": role}))
    assert _supers(app) == {ANN}


def test_the_older_owner_role_counts_as_super_admin(app):
    app.state.store.set_user_role(ANN, "owner")
    _refused(_in(app, ANN).delete(f"/api/org/members/{ANN.upper()}"))
    _second(app, "owner")
    assert _in(app, ANN).delete(f"/api/org/members/{ANN}").status_code == 200
    assert _supers(app) == {BEN}


def test_someone_who_never_signed_in_does_not_count(app):
    _second(app, signed_in=False)
    _refused(_in(app, ANN).delete(f"/api/org/members/{ANN}"))
    _refused(_in(app, ANN).patch(f"/api/org/members/{ANN}", json={"role": "member"}))
    assert ANN in _supers(app)


def test_a_leftover_seeded_primary_does_not_count(app):
    app.state.store.seed_primary_user("left@example.com")
    _refused(_in(app, ANN).delete(f"/api/org/members/{ANN}"))


def test_with_two_either_may_leave_and_then_the_other_may_not(app):
    _second(app)
    assert _in(app, ANN).patch(f"/api/org/members/{BEN}",
                               json={"role": "admin"}).status_code == 200
    _refused(_in(app, ANN).patch(f"/api/org/members/{ANN}", json={"role": "admin"}))
    app.state.store.set_user_role(BEN, "super_admin")
    assert _in(app, BEN).delete(f"/api/org/members/{ANN}").status_code == 200
    assert app.state.store.get_user(ANN) is None
    _refused(_in(app, BEN).delete(f"/api/org/members/{BEN}"))


def test_members_and_plain_admins_are_still_removed_and_changed(app):
    _second(app, "admin")
    c = _in(app, ANN)
    assert c.patch(f"/api/org/members/{MAY}", json={"role": "admin"}).status_code == 200
    assert c.patch(f"/api/org/members/{ANN}", json={"role": "super_admin"}).status_code == 200
    for e in (MAY, BEN):
        assert c.delete(f"/api/org/members/{e}").status_code == 200
    assert c.patch(f"/api/org/members/{MAY}", json={"role": "admin"}).status_code == 404


def _both(app, call):
    """Ann acts on Ben while Ben acts on Ann."""
    ann, ben, out = _in(app, ANN), _in(app, BEN), []
    ts = [threading.Thread(target=lambda c=c, e=e: out.append(call(c, e).status_code))
          for c, e in ((ann, BEN), (ben, ANN))]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    return sorted(out)


def _meet(monkeypatch, owner, name):
    """Hold each call until the other one gets there too (or a second passes)."""
    real, gate = getattr(owner, name, None), threading.Barrier(2)
    if real is None:
        return

    def held(*a, **k):
        try:
            gate.wait(1)
        except threading.BrokenBarrierError:
            pass
        return real(*a, **k)
    monkeypatch.setattr(owner, name, held)


def test_two_who_demote_each_other_leave_one(app, monkeypatch):
    _second(app)
    for name in ("set_user_role", "change_member_role"):
        _meet(monkeypatch, app.state.store, name)
    out = _both(app, lambda c, e: c.patch(f"/api/org/members/{e}", json={"role": "member"}))
    assert len(_supers(app)) == 1
    assert out == [200, 403]


def test_two_who_remove_each_other_leave_one_who_keeps_access(app, monkeypatch):
    _second(app)
    from neo.web import cut_access as mod
    _meet(monkeypatch, mod, "cut_access")
    _meet(monkeypatch, app.state.store, "change_member_role")
    out = _both(app, lambda c, e: c.delete(f"/api/org/members/{e}"))
    left = _supers(app)
    assert len(left) == 1 and out == [200, 403]
    _in(app, left.pop())        # the password was not taken from the one who stays


def test_a_removal_that_could_not_cut_access_changes_nothing(app, monkeypatch):
    _second(app, "owner")
    from neo.web import cut_access as mod

    def broken(*a):
        raise OSError("disk")
    monkeypatch.setattr(mod, "cut_access", broken)
    c = _in(app, ANN)
    assert c.delete(f"/api/org/members/{BEN}").status_code == 503
    assert app.state.store.get_user(BEN)["role"] == "owner"


def test_somebody_made_super_admin_during_their_removal_stays(app, monkeypatch):
    from neo.web import cut_access as mod
    real = mod.cut_access

    def promoted(store, email):
        real(store, email)
        store.set_user_role(email, "super_admin")
    monkeypatch.setattr(mod, "cut_access", promoted)
    r = _in(app, ANN).delete(f"/api/org/members/{MAY}")
    assert r.status_code == 409 and r.json()["error"] == "member_changed"
    assert app.state.store.get_user(MAY)["role"] == "super_admin"
