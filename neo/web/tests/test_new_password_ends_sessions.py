"""A new password, or being removed, ends the sign-ins that came before it.

Works on signing out alone: nothing here needs Delete my account.
"""
from __future__ import annotations

import sqlite3

import pytest

from neo.core import password_reset as pr
from neo.core import passwords as pw
from neo.core import web_sessions as ws
from neo.web.tests.test_sign_out_ends_session import (  # noqa: F401 - app is a fixture
    BOSS, COOKIE, GOOD, KIM, PAT, _browser, _craft, _in, _legacy, _open, _signin, app)

NEW = "a brand new passphrase"


@pytest.fixture(autouse=True)
def _own_state(monkeypatch, tmp_path):
    from neo.web.routes import browser_session as bs
    monkeypatch.setattr(bs, "_DEVICES_FILE", tmp_path / "devices.json")
    yield
    # Two old-style cookies made in the same second are the same cookie: do
    # not let one test's ended session reach the next.
    ws._ended.clear()
    ws._cutoffs.clear()


def _change(c, current=GOOD, new=NEW):
    return c.post("/api/me/password", json={"current": current, "new": new})


def _rows(app, sql, *args):
    c = sqlite3.connect(app.state.store.db_path)
    try:
        got = c.execute(sql, args).fetchall()
        c.commit()
        return got
    finally:
        c.close()


def _pair(app, email, device_id, token):
    from neo.core import devices
    from neo.web.routes import browser_session as bs
    bs._save_devices([*bs._load_devices(),
                      {"device_id": device_id, "owner": email, "token_sha": token}])
    devices.upsert_device(device_id, label=device_id, owner_email=email)


def _device_ids(app):
    from neo.web.routes import browser_session as bs
    return ({r["device_id"] for r in bs._load_devices()},
            {r[0] for r in _rows(app, "SELECT device_id FROM devices")})


# --- changing it yourself ---------------------------------------------------

def test_changing_the_password_keeps_this_browser_and_ends_the_others(app):
    here, there, kim = _browser(app), _browser(app), _browser(app)
    old_here, old_there = _signin(here), _signin(there)
    _signin(kim, KIM)
    legacy = _legacy(PAT)
    assert _in(app, legacy)
    r = _change(here)
    assert r.status_code == 200 and r.json()["other_sessions_ended"] is True
    assert here.get("/api/me").status_code == 200
    assert _in(app, here.cookies[COOKIE])
    assert there.get("/api/me").status_code == 401
    # Not even a copy of the cookie this browser had a moment ago.
    assert not _in(app, old_here) and not _in(app, old_there) and not _in(app, legacy)
    assert kim.get("/api/me").status_code == 200


def test_it_still_holds_after_a_restart(app):
    here = _browser(app)
    old = _signin(here)
    _change(here)
    ws._ended.clear()
    ws._cutoffs.clear()
    assert not _in(app, old)
    assert here.get("/api/me").status_code == 200


def test_a_refused_change_ends_nothing(app):
    here, there = _browser(app), _browser(app)
    _signin(here), _signin(there)
    assert _change(here, current="not my password").status_code == 403
    assert _change(here, new="short").status_code == 400
    assert here.get("/api/me").status_code == there.get("/api/me").status_code == 200


def test_the_other_person_in_this_browser_keeps_their_sign_in(app):
    c = _browser(app)
    _signin(c, KIM)
    _signin(c, PAT)
    before = {a["email"]: a["sid"] for a in _open(c.cookies[COOKIE])["accounts"]}
    _change(c)
    sess = _open(c.cookies[COOKIE])
    after = {a["email"]: a["sid"] for a in sess["accounts"]}
    assert after[KIM] == before[KIM] and after[PAT] != before[PAT]
    assert sess["user"]["sid"] == after[PAT]
    assert c.get("/api/me").status_code == 200


def test_signing_out_after_a_change_ends_the_kept_sign_in(app):
    c = _browser(app)
    _signin(c)
    _change(c)
    kept = c.cookies[COOKIE]
    c.post("/logout", follow_redirects=False)
    assert not _in(app, kept)


def test_a_slow_request_with_the_old_cookie_does_not_sign_this_browser_out(app):
    """The page polls all the time: a request that left with the old cookie
    can be answered after the new one was set. Its answer must not touch it."""
    here = _browser(app)
    old = _signin(here)
    _change(here)
    late = _browser(app, old).get("/api/me")
    assert late.status_code == 401
    assert "set-cookie" not in late.headers
    c = _browser(app)                        # and the same after signing out
    old = _signin(c, KIM)
    c.post("/logout", follow_redirects=False)
    assert "set-cookie" not in _browser(app, old).get("/api/me").headers


def test_an_ended_cookie_can_still_be_used_to_sign_in_again(app):
    here = _browser(app)
    old = _signin(here)
    here.post("/logout", follow_redirects=False)
    again = _browser(app, old)
    r = again.post("/auth/password/login", json={"email": PAT, "password": GOOD})
    assert r.status_code == 200 and COOKIE in r.headers["set-cookie"]
    assert again.get("/api/me").status_code == 200


def test_a_password_change_leaves_paired_devices_and_notifications_alone(app):
    here = _browser(app)
    _signin(here)
    _pair(app, PAT, "pats-mac", "t1")
    _rows(app, "INSERT INTO push_subscriptions (endpoint, user_email, p256dh, auth,"
               " created_at, last_seen_at) VALUES ('https://push.example/1', ?, 'k', 'a', 1, 1)", PAT)
    assert _change(here).status_code == 200
    assert _device_ids(app) == ({"pats-mac"}, {"pats-mac"})
    assert _rows(app, "SELECT count(*) FROM push_subscriptions") == [(1,)]


def test_app_links_opened_before_the_change_stop(app):
    from neo.domain import org_apps
    here = _browser(app)
    _signin(here)
    assert org_apps.app_tokens_revoked_at(PAT) == 0
    _change(here)
    assert org_apps.app_tokens_revoked_at(PAT) > 0
    assert org_apps.app_tokens_revoked_at(KIM) == 0


def test_a_database_that_will_not_write_is_said_out_loud(app, monkeypatch):
    here = _browser(app)
    _signin(here)

    def broken(*_a, **_k):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(ws, "_write", broken)
    r = _change(here)
    assert r.status_code == 200 and r.json()["other_sessions_ended"] is False


# --- somebody else does it, or the emailed link ------------------------------

def test_the_reset_link_ends_every_sign_in(app):
    a, b, kim = _browser(app), _browser(app), _browser(app)
    _signin(a), _signin(b), _signin(kim, KIM)
    token = pr.mint(PAT, db=app.state.store)
    r = a.post("/reset", json={"token": token, "password": NEW, "confirm": NEW})
    assert r.status_code == 200, r.text
    # b holds the old sign-in; a used the link and was signed in there too:
    # the change was made in a, by its owner, so a stays.
    assert b.get("/api/me").status_code == 401
    assert a.get("/api/me").status_code == 200
    assert kim.get("/api/me").status_code == 200
    fresh = _browser(app)
    assert fresh.post("/auth/password/login",
                      json={"email": PAT, "password": NEW}).status_code == 200
    assert fresh.get("/api/me").status_code == 200


def test_the_reset_link_in_a_signed_out_browser_signs_nobody_in(app):
    old = _signin(_browser(app))
    c = _browser(app)
    token = pr.mint(PAT, db=app.state.store)
    assert c.post("/reset", json={"token": token, "password": NEW,
                                  "confirm": NEW}).status_code == 200
    assert c.get("/api/me").status_code == 401 and not _in(app, old)


@pytest.mark.parametrize("how", ["reset", "set", "clear"])
def test_an_admin_changing_it_ends_their_sessions_not_the_admins(app, how):
    boss, pat = _browser(app), _browser(app)
    _signin(boss, BOSS), _signin(pat)
    url = f"/api/org/users/{PAT}/password"
    r = (boss.delete(url) if how == "clear"
         else boss.post(url, json={"password": NEW} if how == "set" else {}))
    assert r.status_code == 200 and r.json()["other_sessions_ended"] is True
    assert pat.get("/api/me").status_code == 401
    assert boss.get("/api/me").status_code == 200


def test_an_admin_setting_their_own_password_stays_signed_in_here(app):
    boss, other = _browser(app), _browser(app)
    _signin(boss, BOSS), _signin(other, BOSS)
    assert boss.post(f"/api/org/users/{BOSS}/password",
                     json={"password": NEW}).status_code == 200
    assert boss.get("/api/me").status_code == 200
    assert other.get("/api/me").status_code == 401


# --- removed from the organization -------------------------------------------

def test_removing_a_member_cuts_everything_of_theirs_and_nothing_else(app):
    from neo.domain import org_apps
    boss, pat, kim = _browser(app), _browser(app), _browser(app)
    _signin(boss, BOSS), _signin(kim, KIM)
    old = _signin(pat)
    pr.mint(PAT, db=app.state.store)
    pr.mint(KIM, db=app.state.store)
    _pair(app, PAT, "pats-mac", "t1")
    _pair(app, KIM, "kims-mac", "t2")
    for n, who in enumerate((PAT, KIM)):
        _rows(app, "INSERT INTO push_subscriptions (endpoint, user_email, p256dh, auth,"
                   " created_at, last_seen_at) VALUES (?, ?, 'k', 'a', 1, 1)", f"https://push.example/{n}", who)
    r = boss.delete(f"/api/org/members/{PAT}")
    assert r.status_code == 200, r.text
    assert pat.get("/api/me").status_code == 401 and not _in(app, old)
    assert not pw.has_password(PAT, db=app.state.store)
    assert org_apps.app_tokens_revoked_at(PAT) > 0
    assert _device_ids(app) == ({"kims-mac"}, {"kims-mac"})
    assert _rows(app, "SELECT user_email FROM push_subscriptions") == [(KIM,)]
    assert _rows(app, "SELECT email FROM password_reset_tokens") == [(KIM,)]
    assert kim.get("/api/me").status_code == boss.get("/api/me").status_code == 200


def test_somebody_added_back_starts_clean(app):
    boss, pat = _browser(app), _browser(app)
    _signin(boss, BOSS)
    old = _signin(pat)
    boss.delete(f"/api/org/members/{PAT}")
    s = app.state.store
    assert boss.post("/api/org/members",
                     json={"email": PAT, "role": "member"}).status_code == 200
    assert not _in(app, old)
    assert _browser(app).post("/auth/password/login", json={
        "email": PAT, "password": GOOD}).status_code == 401
    pw.set_password(PAT, NEW, db=s)
    c = _browser(app)
    assert c.post("/auth/password/login",
                  json={"email": PAT, "password": NEW}).status_code == 200
    assert c.get("/api/me").status_code == 200


def test_nobody_is_removed_when_their_access_cannot_be_cut(app, monkeypatch):
    boss = _browser(app)
    _signin(boss, BOSS)

    def broken(*_a, **_k):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(ws, "_write", broken)
    r = boss.delete(f"/api/org/members/{PAT}")
    assert r.status_code == 503 and r.json()["error"] == "access_not_cut"
    assert app.state.store.get_user(PAT)


def test_a_sign_in_under_their_other_address_ends_too(app):
    app.state.store.add_alias("patty@example.org", PAT)
    app.state.store.add_alias("pat", PAT)           # a nickname, not an address
    app.state.store.add_alias(KIM, PAT)             # an account of its own
    assert sorted(ws.addresses(app.state.store, PAT)) == [PAT, "patty@example.org"]
    alias = _craft({"user": {"email": "patty@example.org", "name": "p",
                             "provider": "google", "user_id": "x", "role": "member",
                             "sid": "abc.1"}})
    c = _browser(app)
    _signin(c)
    _change(c)
    assert not _in(app, alias)
