"""Signing out ends that session on the server, not only in the browser.

The session is a signed cookie, so before this a COPY of the cookie taken
before sign-out went on working for up to 14 days after it. Every test here
drives the real app with two cookie jars.
"""
from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path

import pytest
from itsdangerous import TimestampSigner
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import passwords as pw  # noqa: E402

BOSS, PAT, KIM = "boss@example.net", "pat@example.net", "kim@example.net"
GOOD = "correct horse battery"
SECRET = "test-secret-do-not-use"
COOKIE = "vulcan_session"
WHO = "/api/me/profile"


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "s.db"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    for k in ("ECHO_PRIMARY_USER", "VULCAN_ALLOWED_EMAILS", "VULCAN_ALLOWED_DOMAINS",
              "GOOGLE_CLIENT_ID", "MICROSOFT_CLIENT_ID"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", SECRET)
    for lim in (pw.EMAIL_LIMITER, pw.ADDR_LIMITER):
        lim._hits.clear()
    # Two tests in one second sign the same cookie: forget what the last one ended.
    from neo.core import web_sessions
    web_sessions._ended.clear()
    web_sessions._cutoffs.clear()
    import neo.web.app as m
    a = m.create_app()
    s = a.state.store
    for email, role in ((BOSS, "super_admin"), (PAT, "member"), (KIM, "member")):
        s.upsert_user(email, email.split("@")[0], "invite")
        s.set_user_role(email, role)
        pw.set_password(email, GOOD, db=s)
    return a


def _browser(app, cookie=None):
    c = TestClient(app, base_url="https://testserver")
    if cookie:
        c.cookies.set(COOKIE, cookie, domain="testserver.local")
    return c


def _signin(c, email=PAT):
    r = c.post("/auth/password/login", json={"email": email, "password": GOOD})
    assert r.status_code == 200, r.text
    return c.cookies[COOKIE]


def _status(c):
    return c.get("/auth/session-probe-missing").status_code, c.get("/api/me").status_code


def _in(app, cookie):
    """Is a browser holding exactly this cookie signed in?"""
    return _browser(app, cookie).get("/api/me").status_code == 200


def test_a_cookie_copied_before_sign_out_stops_working(app):
    c = _browser(app)
    copied = _signin(c)
    assert _in(app, copied)
    c.post("/logout", follow_redirects=False)
    assert not _in(app, copied)


def _craft(sess: dict) -> str:
    """A cookie exactly as the server signs one."""
    return TimestampSigner(SECRET).sign(
        base64.b64encode(json.dumps(sess).encode())).decode()


def _open(cookie: str) -> dict:
    return json.loads(base64.b64decode(TimestampSigner(SECRET).unsign(cookie.encode())))


def _legacy(*emails):
    """A session from before sessions had ids."""
    ids = [{"email": e, "name": e, "provider": "google", "user_id": "x", "role": "member"}
           for e in emails]
    return _craft({"user": ids[-1], "accounts": ids})


def test_sign_out_survives_a_restart(app, monkeypatch):
    c = _browser(app)
    copied = _signin(c)
    c.get("/logout", follow_redirects=False)
    from neo.core import web_sessions as ws
    ws._ended.clear()                       # a new process remembers nothing
    assert not _in(app, copied)


def test_other_devices_stay_signed_in(app):
    phone, laptop = _browser(app), _browser(app)
    _signin(phone)
    _signin(laptop)
    phone.post("/logout", follow_redirects=False)
    assert phone.get("/api/me").status_code == 401
    assert laptop.get("/api/me").status_code == 200


def test_signing_out_again_after_signing_in_again_ends_every_copy(app):
    c = _browser(app)
    first = _signin(c)
    second = _signin(c)                     # same browser, same person
    assert _in(app, first) and _in(app, second)
    c.post("/logout", follow_redirects=False)
    assert not _in(app, first) and not _in(app, second)
    third = _signin(c)                      # and signing in still works
    assert _in(app, third)


def test_an_existing_session_survives_the_update_and_can_be_ended(app):
    old = _legacy(PAT)
    c = _browser(app, old)
    assert c.get("/api/me").status_code == 200
    now = c.cookies[COOKIE]
    assert _open(now)["user"]["sid"] == _open(now)["accounts"][0]["sid"]
    assert _open(now)["user"]["sid"].endswith(".0")    # not a fresh sign-in
    c.post("/logout", follow_redirects=False)
    assert not _in(app, old) and not _in(app, now)


def _respelled(cookie: str) -> str:
    """The same signature with its unused last bits changed: still valid."""
    abc = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    return cookie[:-1] + abc[abc.index(cookie[-1]) ^ 1]


@pytest.mark.parametrize("header", [
    lambda c: f"a[b=1; {COOKIE}={c}",             # names Python's own parser gives up on
    lambda c: f'p={{"x":1}}; {COOKIE}={c}',
    lambda c: f"foo; {COOKIE}={c}",
    lambda c: f"{COOKIE}={_respelled(c)}",
], ids=["odd-name", "json", "bare-word", "respelled-signature"])
def test_an_ended_old_session_is_known_however_its_cookie_is_sent(app, header):
    old = _legacy(PAT)

    def sent():
        return TestClient(app, base_url="https://testserver").get(
            "/api/me", headers={"cookie": header(old)}).status_code

    assert sent() == 200
    _browser(app, old).post("/logout", follow_redirects=False)
    assert sent() == 401


def test_an_ordinary_request_does_not_rewrite_the_cookie(app):
    c = _browser(app)
    _signin(c)
    assert "set-cookie" not in c.get("/api/me").headers


def test_signing_out_one_account_ends_only_that_one(app):
    c = _browser(app)
    _signin(c, PAT)
    both = _signin(c, KIM)
    assert {a["email"] for a in _open(both)["accounts"]} == {PAT, KIM}
    r = c.post("/auth/logout-one", json={"email": KIM})
    assert r.json() == {"ok": True, "active": PAT}
    assert c.get("/api/me").status_code == 200
    # The copy: Kim is gone, and Pat is not made active in her place.
    thief = _browser(app, both)
    assert thief.get("/api/me").status_code == 401
    assert thief.post("/auth/switch", json={"email": KIM}).status_code == 404
    assert thief.post("/auth/switch", json={"email": PAT}).status_code == 200


def test_sign_out_of_everyone_in_the_browser_ends_them_all(app):
    c = _browser(app)
    _signin(c, PAT)
    both = _signin(c, KIM)
    c.post("/logout", follow_redirects=False)
    thief = _browser(app, both)
    assert thief.get("/api/me").status_code == 401
    for e in (PAT, KIM):
        assert thief.post("/auth/switch", json={"email": e}).status_code == 404


def test_signed_out_everywhere_ends_old_and_new_style_sessions_only_for_that_person(app):
    from neo.core import web_sessions as ws
    a, b, k = _browser(app), _browser(app), _browser(app)
    copies = [_signin(a), _signin(b), _legacy(PAT)]
    _signin(k, KIM)
    ws.end_everywhere(app.state.store, ["Pat@Example.net"])
    assert [_in(app, c) for c in copies] == [False] * 3
    assert k.get("/api/me").status_code == 200
    assert _in(app, _signin(_browser(app)))  # a sign-in after it is good
    ws._ended.clear(), ws._cutoffs.clear()
    assert [_in(app, c) for c in copies] == [False] * 3


def test_the_lists_hold_no_address_and_are_pruned(app):
    import sqlite3
    from neo.core import web_sessions as ws
    ws.end_everywhere(app.state.store, [PAT])
    ws.end(app.state.store, ["abc"])
    c = sqlite3.connect(app.state.store.db_path)
    assert "pat" not in str(c.execute("SELECT * FROM session_cutoffs").fetchall())
    c.execute("UPDATE ended_sessions SET ended_at = ended_at - ?", (ws.KEEP_SECS + 5,))
    c.commit()
    ws.end(app.state.store, ["def"])
    assert c.execute("SELECT sid FROM ended_sessions").fetchall() == [("def",)]


def test_an_unreadable_database_vouches_for_nobody_and_signs_nobody_out(app, monkeypatch):
    from neo.core import web_sessions as ws
    c = _browser(app)
    _signin(c)

    def boom(*a):
        raise ws.SessionsUnreadable("x")
    monkeypatch.setattr(ws, "ended", boom)
    r = c.get("/api/me")
    assert r.status_code == 503 and "set-cookie" not in r.headers
    assert _browser(app).get("/login").status_code == 200
    monkeypatch.undo()


def test_a_turn_token_request_is_not_a_session(app):
    """No cookie in, none out: a turn's identity is never stamped or stored."""
    from neo.core import turn_principal as tp
    s = app.state.store
    n, _ = s.get_or_create_task(thread_ts="web-t1", session_uuid="u1", conversation_id=None,
                                local_task_id="web-t1", user_message="hi", now=1000,
                                task_kind="dm_claude", owner_email=PAT)
    c = TestClient(app, base_url="https://testserver", client=("127.0.0.1", 5000))
    r = c.get("/api/me", headers={"X-Neo-Turn-Token": tp.mint(n, PAT)})
    assert r.status_code == 200 and "set-cookie" not in r.headers


def test_leaving_a_guest_link_ends_a_copy_of_it(app, monkeypatch):
    from neo.core import org_config as oc
    oc.set("guest_links_enabled", True, db=app.state.store)
    g = {"t": 1, "e": "g@example.org", "g": 1, "j": "a" * 64, "v": 5, "s": 5}
    cookie = _craft({"guest_link": g})
    seen = []
    from neo.core import guest_links as gl
    monkeypatch.setattr(gl, "session_ident", lambda st, sess, **k: (
        seen.append(bool(sess.get("guest_link"))), (_ for _ in ()).throw(gl.GuestLinkError("no_guest_session")))[1])
    _browser(app, cookie).get("/api/guest/task")
    _browser(app, cookie).post("/api/guest/leave")
    _browser(app, cookie).get("/api/guest/task")
    assert seen == [True, False]


def test_an_open_socket_hangs_up_after_sign_out(app):
    from starlette.websockets import WebSocketDisconnect

    async def echo(ws):
        await ws.accept()
        try:
            while True:
                await ws.send_text(await ws.receive_text())
        except WebSocketDisconnect:
            pass
    app.router.add_websocket_route("/ws/echo-test", echo)
    c = _browser(app)
    copied = _signin(c)
    with _browser(app, copied).websocket_connect("wss://testserver/ws/echo-test",
                                    headers={"origin": "https://testserver"}) as ws:
        ws.send_text("a")
        assert ws.receive_text() == "a"
        c.post("/logout", follow_redirects=False)
        ws.send_text("b")
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_text()
        assert e.value.code == 4401


def test_the_log_says_a_refused_session_was_signed_out(app, caplog):
    c = _browser(app)
    copied = _signin(c)
    c.post("/logout", follow_redirects=False)
    with caplog.at_level("WARNING", logger="neo.web.session_diag"):
        _browser(app, copied).get("/api/me")
    assert "reason=ended" in caplog.text
