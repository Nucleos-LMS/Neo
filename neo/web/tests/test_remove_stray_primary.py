"""A super admin can remove a never-used "primary" row that a test run seeded,
and put it back; every other primary row stays unremovable.
All rows here are invented and live in a throwaway database."""
import sqlite3

import pytest
from fastapi.testclient import TestClient

from neo.core import storage

REAL = "boss@corp-a.example"
SUPER = "second@corp-a.example"
ADMIN = "admin@corp-a.example"
STRAY = "leftover@example.com"
T0 = 1700000000
COLS = "id, email, name, provider, role, is_primary, created_at, last_seen_at"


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
    for e, r in ((SUPER, "super_admin"), (ADMIN, "admin")):
        s.upsert_user(e, e, "microsoft")
        s.set_user_role(e, r)
    s.seed_primary_user(STRAY, now=T0)
    return a


@pytest.fixture
def as_user(app, monkeypatch):
    from neo.web.routes import org

    def make(email):
        monkeypatch.setattr(org, "_user_from_session", lambda r: {"email": email})
        return TestClient(app, base_url="https://testserver")
    return make


def _rows(app):
    c = sqlite3.connect(app.state.store.db_path)
    try:
        return {r[1]: r for r in c.execute(f"SELECT {COLS} FROM users")}
    finally:
        c.close()


def _sql(app, q, *a):
    c = sqlite3.connect(app.state.store.db_path)
    c.execute(q, a)
    c.commit()
    c.close()


def test_two_rows_can_be_primary_and_only_the_stray_is_marked(app, as_user):
    assert sum(r[5] for r in _rows(app).values()) == 2
    body = as_user(REAL).get("/api/org/members").json()
    assert [m["email"] for m in body["members"] if m["stray_primary"]] == [STRAY]
    assert body["removed_strays"] == []


@pytest.mark.parametrize("who", [REAL, SUPER])
def test_remove_then_put_back_is_exact(app, as_user, who):
    c, before = as_user(who), _rows(app)
    r = c.delete(f"/api/org/members/{STRAY}")
    assert r.status_code == 200 and r.json()["can_restore"]
    after = _rows(app)
    assert after == {k: v for k, v in before.items() if k != STRAY}
    assert c.get("/api/org/members").json()["removed_strays"] == [STRAY]
    assert c.post(f"/api/org/members/{STRAY}/restore").status_code == 200
    assert _rows(app) == before
    assert c.get("/api/org/members").json()["removed_strays"] == []
    # once only, and the row can be removed again
    assert c.post(f"/api/org/members/{STRAY}/restore").status_code == 404
    assert c.delete(f"/api/org/members/{STRAY}").status_code == 200


@pytest.mark.parametrize("change", [
    "name = 'X'", "provider = 'google'", "provider = 'invite'",
    "last_seen_at = last_seen_at + 1", "last_seen_at = NULL",
    "role = 'super_admin'",
])
def test_a_row_that_differs_at_all_is_refused(app, as_user, change):
    _sql(app, f"UPDATE users SET {change} WHERE email = ?", STRAY)
    before = _rows(app)
    r = as_user(REAL).delete(f"/api/org/members/{STRAY}")
    assert r.status_code == 400
    assert r.json()["error"] == "cannot_remove_primary_owner"
    assert _rows(app) == before


def test_a_real_looking_address_is_refused(app, as_user):
    # example.edu is not on the reserved list, so it counts as a real address.
    app.state.store.seed_primary_user("ghost@example.edu", now=T0)
    r = as_user(REAL).delete("/api/org/members/ghost@example.edu")
    assert r.status_code == 400 and "ghost@example.edu" in _rows(app)


@pytest.mark.parametrize("change", ["role = 'admin'", "is_primary = 0"])
def test_refused_unless_the_real_primary_stays_super(app, as_user, change):
    _sql(app, f"UPDATE users SET {change} WHERE email = ?", REAL)
    r = as_user(SUPER).delete(f"/api/org/members/{STRAY}")
    assert r.json().get("reason") == "configured_primary_not_super_admin"
    assert STRAY in _rows(app)


def test_the_configured_primary_is_never_removable(app, as_user, monkeypatch):
    assert as_user(SUPER).delete(f"/api/org/members/{REAL}").status_code == 400
    # even when it looks exactly like a stray, or when none is configured
    for configured in (STRAY, ""):
        monkeypatch.setattr(storage, "_primary_email", lambda db=None, v=configured: v)
        r = as_user(SUPER).delete(f"/api/org/members/{STRAY}")
        assert r.json()["reason"] == "configured_primary_or_unknown"
    assert {REAL, STRAY} <= set(_rows(app))


def test_only_another_super_admin_may_do_it(app, as_user):
    assert as_user(ADMIN).delete(f"/api/org/members/{STRAY}").status_code == 403
    assert as_user(STRAY).delete(f"/api/org/members/{STRAY}").status_code == 403
    assert STRAY in _rows(app)
    as_user(REAL).delete(f"/api/org/members/{STRAY}")
    assert as_user(ADMIN).post(f"/api/org/members/{STRAY}/restore").status_code == 403
    assert STRAY not in _rows(app)


def test_put_back_never_overwrites_a_newer_row(app, as_user):
    c = as_user(REAL)
    c.delete(f"/api/org/members/{STRAY}")
    app.state.store.upsert_user(STRAY, "New", "google")
    before = _rows(app)
    assert c.post(f"/api/org/members/{STRAY}/restore").status_code == 409
    assert _rows(app) == before


def test_if_the_delete_fails_nothing_is_changed(app):
    _sql(app, "CREATE TRIGGER no_del BEFORE DELETE ON users "
              "BEGIN SELECT RAISE(ABORT, 'no'); END")
    before = _rows(app)
    with pytest.raises(sqlite3.IntegrityError):
        app.state.store.remove_stray_primary(STRAY, actor=REAL)
    assert _rows(app) == before
    assert app.state.store.stray_primaries()["removed"] == []


def test_a_removed_row_stays_gone_when_the_store_reopens(app):
    s = app.state.store
    assert s.remove_stray_primary(STRAY, actor=REAL) is None
    storage.Store(s.db_path)
    assert STRAY not in _rows(app) and REAL in _rows(app)


def test_an_agent_turn_can_do_neither():
    from neo.web.turn_auth import HUMAN_TAP_ROUTES
    for method, path in (("DELETE", f"/api/org/members/{STRAY}"),
                         ("POST", f"/api/org/members/{STRAY}/restore")):
        assert any(m in ("*", method) and rx.match(path) for m, rx in HUMAN_TAP_ROUTES)
