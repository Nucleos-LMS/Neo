"""Guest links: one shared task, read-only, no account.

Covers the brief's required cases:
  * token sign / verify / expiry / tamper / revocation (unshare AND revoke)
  * a new device must pass the emailed one-time code (forwarded-link case),
    with TTL, attempt cap and send rate limit
  * deny-by-default: a guest session reaches NOTHING under /api outside the
    allowlist — proven against every registered route AND a canary route
    that has no auth check of its own (so the guard, not the handlers, is
    what is being tested; break the guard and the canary test fails)
  * setting OFF: every guest route 404s and the owner payload is unchanged

Hermetic: tmp SQLite store, fake OAuth login, the code mailer replaced by a
capture list (nothing is ever sent).
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

OWNER = "alex@example.com"
GUEST = "pat@outside.test"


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
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "gl.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", OWNER)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-guest-links")
    monkeypatch.delenv("ECHO_APPROVAL_SECRET", raising=False)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as vulcan_app_mod
    a = vulcan_app_mod.create_app()

    # Canary: an /api route with NO auth check at all. Only the guard stands
    # between a guest session and it.
    async def _canary():
        return {"canary": True}
    a.add_api_route("/api/zz-guest-canary", _canary, methods=["GET"])
    return a


@pytest.fixture
def store(app):
    return app.state.store


@pytest.fixture
def sent(monkeypatch):
    from neo.core import guest_links as gl
    box: list[dict] = []
    monkeypatch.setattr(gl, "mailer", lambda to, subject, text, html: box.append(
        {"to": to, "subject": subject, "text": text, "html": html}))
    return box


def _client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email=OWNER):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Owner"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _enable(store, on=True):
    from neo.core import org_config
    org_config.set("guest_links_enabled", on, by=OWNER, db=store)
    org_config._clear_cache()


def _task(store, msg="Quarterly plan"):
    now = int(time.time())
    n, _ = store.get_or_create_task(
        thread_ts=f"thr-{now}-{msg}", session_uuid="s", conversation_id="c",
        local_task_id=msg, user_message=msg, now=now, task_kind="dm_claude",
        owner_email=OWNER)
    return n


def _code(sent):
    return re.search(r"\b(\d{6})\b", sent[-1]["text"]).group(1)


def _open_verified(app, store, sent, n, email=GUEST):
    from neo.core import guest_links as gl
    tok = gl.mint(store, n, email, issued_by=OWNER)
    c = _client(app)
    r = c.post("/api/guest/open", json={"token": tok})
    assert r.status_code == 200, r.text
    assert c.post("/api/guest/code/send").status_code == 200
    r = c.post("/api/guest/code/verify", json={"code": _code(sent)})
    assert r.status_code == 200, r.text
    return c, tok


# ---------------------------------------------------------------------------
# setting
# ---------------------------------------------------------------------------
def test_setting_registered_default_off_admin_only():
    from neo.core import org_config
    typ, default, _d, admin_only = org_config.REGISTRY["guest_links_enabled"]
    assert typ is bool and default is False and admin_only is True


def test_setting_off_every_guest_route_404s(app, store):
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    c = _client(app)
    for method, path, body in [
        ("post", "/api/guest/open", {"token": "x"}),
        ("post", "/api/guest/code/send", None),
        ("post", "/api/guest/code/verify", {"code": "123456"}),
        ("get", "/api/guest/task", None),
        ("get", "/api/guest/attachments/a.txt", None),
        ("post", "/api/guest/leave", None),
    ]:
        fn = getattr(c, method)
        r = fn(path, json=body) if body is not None else fn(path)
        assert r.status_code == 404, (path, r.status_code)
    _login(c, app)
    r = c.delete(f"/api/tasks/{n}/participants/{GUEST}/guest-link")
    assert r.status_code == 404


def test_setting_off_participants_payload_unchanged(app, store):
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    c = _client(app)
    _login(c, app)
    body = c.get(f"/api/tasks/{n}/participants").json()
    assert set(body) == {"owner", "owner_name", "participants"}
    [person] = body["participants"]
    assert set(person) == {"email", "name", "via"}
    assert (person["email"], person["via"]) == (GUEST, "manual")


def test_setting_off_no_link_in_invite(store):
    from neo.core import guest_links as gl
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    assert gl.link_for_invite(store, n, GUEST, issued_by=OWNER,
                              base_url="https://neo.test") is None


# ---------------------------------------------------------------------------
# token
# ---------------------------------------------------------------------------
def test_token_sign_verify_roundtrip(app, store):
    from neo.core import guest_links as gl
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    tok = gl.mint(store, n, GUEST, issued_by=OWNER)
    ident = gl.verify(store, tok)
    assert ident["task_number"] == n and ident["email"] == GUEST
    # Only a hash of the link id is stored.
    import sqlite3
    with sqlite3.connect(str(store.db_path)) as c:
        rows = c.execute("SELECT jti_sha FROM guest_links").fetchall()
    assert rows and all(len(r[0]) == 64 for r in rows)
    assert all(r[0] not in tok for r in rows)


def test_token_requires_share_row(app, store):
    from neo.core import guest_links as gl
    _enable(store)
    n = _task(store)
    with pytest.raises(gl.GuestLinkError) as e:
        gl.mint(store, n, GUEST)
    assert e.value.code == "not_shared"


def test_token_tampered_or_other_secret_rejected(app, store, monkeypatch):
    from neo.core import guest_links as gl
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    tok = gl.mint(store, n, GUEST)
    bad = tok[:-2] + ("AA" if not tok.endswith("AA") else "BB")
    for t in (bad, "", "garbage", tok + "x"):
        with pytest.raises(gl.GuestLinkError) as e:
            gl.verify(store, t)
        assert e.value.code == "invalid"
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "a-different-secret")
    with pytest.raises(gl.GuestLinkError):
        gl.verify(store, tok)


def test_token_expiry(app, store, monkeypatch):
    from neo.core import guest_links as gl
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    tok = gl.mint(store, n, GUEST, ttl=60)
    gl.verify(store, tok)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 3600)
    with pytest.raises(gl.GuestLinkError) as e:
        gl.verify(store, tok)
    assert e.value.code == "expired"


def test_no_secret_refuses_to_mint(app, store, monkeypatch):
    from neo.core import guest_links as gl
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    monkeypatch.delenv("VULCAN_SESSION_SECRET", raising=False)
    monkeypatch.delenv("ECHO_APPROVAL_SECRET", raising=False)
    with pytest.raises(gl.GuestLinkError) as e:
        gl.mint(store, n, GUEST)
    assert e.value.code == "no_signing_secret"


def test_unshare_kills_link_and_reshare_does_not_revive(app, store, sent):
    from neo.core import guest_links as gl
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER, now=1000)
    c, tok = _open_verified(app, store, sent, n)
    assert c.get("/api/guest/task").status_code == 200
    store.unshare_task(n, GUEST)
    assert c.get("/api/guest/task").status_code == 404
    with pytest.raises(gl.GuestLinkError) as e:
        gl.verify(store, tok)
    assert e.value.code == "revoked"
    store.share_task(n, GUEST, shared_by=OWNER, now=2000)  # new generation
    with pytest.raises(gl.GuestLinkError):
        gl.verify(store, tok)
    assert c.get("/api/guest/task").status_code == 404


def test_owner_revoke_keeps_share(app, store, sent):
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    g, _tok = _open_verified(app, store, sent, n)
    assert g.get("/api/guest/task").status_code == 200
    o = _client(app)
    _login(o, app)
    parts = o.get(f"/api/tasks/{n}/participants").json()
    assert parts["guest_links_enabled"] is True
    assert parts["participants"][0]["guest_link"] == "active"
    r = o.delete(f"/api/tasks/{n}/participants/{GUEST}/guest-link")
    assert r.status_code == 200 and r.json()["revoked"] == 1
    assert g.get("/api/guest/task").status_code == 404
    assert store.task_shared_with(n, GUEST)
    parts = o.get(f"/api/tasks/{n}/participants").json()
    assert parts["participants"][0]["guest_link"] == "revoked"


def test_non_owner_cannot_revoke(app, store, monkeypatch):
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    store.share_task(n, "bo@example.com", shared_by=OWNER)
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{OWNER},bo@example.com")
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    c = _client(app)
    _login(c, app, "bo@example.com")
    r = c.delete(f"/api/tasks/{n}/participants/{GUEST}/guest-link")
    assert r.status_code in (403, 404), r.text


def test_disabling_setting_kills_live_session(app, store, sent):
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    g, _ = _open_verified(app, store, sent, n)
    assert g.get("/api/guest/task").status_code == 200
    _enable(store, False)
    assert g.get("/api/guest/task").status_code == 404


# ---------------------------------------------------------------------------
# new device / forwarded link -> emailed code
# ---------------------------------------------------------------------------
def test_open_without_code_reads_nothing(app, store, sent):
    from neo.core import guest_links as gl
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    tok = gl.mint(store, n, GUEST)
    c = _client(app)
    r = c.post("/api/guest/open", json={"token": tok})
    assert r.status_code == 200 and r.json()["verified"] is False
    assert "@" in r.json()["email_hint"] and GUEST not in r.json()["email_hint"]
    assert c.get("/api/guest/task").status_code == 401
    assert c.get("/api/guest/attachments/x.txt").status_code == 401


def test_forwarded_link_needs_code_sent_to_invitee(app, store, sent):
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    _first, tok = _open_verified(app, store, sent, n)
    # Someone else opens the same link in a different browser.
    other = _client(app)
    r = other.post("/api/guest/open", json={"token": tok})
    assert r.json()["verified"] is False
    assert other.get("/api/guest/task").status_code == 401
    other.post("/api/guest/code/send")
    assert sent[-1]["to"] == GUEST  # the code only goes to the invited mailbox
    assert other.post("/api/guest/code/verify",
                      json={"code": "000000" if _code(sent) != "000000" else "111111"}
                      ).status_code == 400
    assert other.get("/api/guest/task").status_code == 401


def test_same_device_reopen_skips_code(app, store, sent):
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    c, tok = _open_verified(app, store, sent, n)
    r = c.post("/api/guest/open", json={"token": tok})
    assert r.json()["verified"] is True


def test_code_attempt_cap(app, store, sent):
    from neo.core import guest_links as gl
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    c = _client(app)
    c.post("/api/guest/open", json={"token": gl.mint(store, n, GUEST)})
    c.post("/api/guest/code/send")
    good = _code(sent)
    wrong = "000000" if good != "000000" else "111111"
    codes = [c.post("/api/guest/code/verify", json={"code": wrong}).status_code
             for _ in range(gl.CODE_MAX_ATTEMPTS)]
    assert codes[-1] == 429
    # Even the right code is dead after the cap.
    assert c.post("/api/guest/code/verify", json={"code": good}).status_code != 200
    assert c.get("/api/guest/task").status_code == 401


def test_code_expiry_and_single_use(app, store, sent, monkeypatch):
    from neo.core import guest_links as gl
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    c = _client(app)
    c.post("/api/guest/open", json={"token": gl.mint(store, n, GUEST)})
    c.post("/api/guest/code/send")
    good = _code(sent)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + gl.CODE_TTL + 5)
    r = c.post("/api/guest/code/verify", json={"code": good})
    assert r.status_code == 400 and r.json()["error"] == "expired_code"
    monkeypatch.setattr(time, "time", real)
    # single use: verify a fresh code, then replaying it fails
    monkeypatch.setattr(time, "time", lambda: real() + gl.CODE_TTL + 120)
    c.post("/api/guest/code/send")
    code2 = _code(sent)
    assert c.post("/api/guest/code/verify", json={"code": code2}).status_code == 200
    assert c.post("/api/guest/code/verify", json={"code": code2}).status_code == 400


def test_code_send_rate_limited(app, store, sent):
    from neo.core import guest_links as gl
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    c = _client(app)
    c.post("/api/guest/open", json={"token": gl.mint(store, n, GUEST)})
    assert c.post("/api/guest/code/send").status_code == 200
    r = c.post("/api/guest/code/send")
    assert r.status_code == 429 and r.json()["error"] == "rate_limited"
    assert len(sent) == 1


def test_code_hour_cap(app, store, sent):
    from neo.core import guest_links as gl
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    ident = gl.verify(store, gl.mint(store, n, GUEST))
    t0 = int(time.time())
    for i in range(gl.CODE_MAX_PER_HOUR):
        gl.send_code(store, ident, now=t0 + i * (gl.CODE_MIN_INTERVAL + 1))
    with pytest.raises(gl.GuestLinkError) as e:
        gl.send_code(store, ident, now=t0 + 10 * gl.CODE_MIN_INTERVAL)
    assert e.value.code == "rate_limited"


def test_codes_stored_hashed(app, store, sent):
    from neo.core import guest_links as gl
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    ident = gl.verify(store, gl.mint(store, n, GUEST))
    gl.send_code(store, ident)
    import sqlite3
    with sqlite3.connect(str(store.db_path)) as c:
        macs = [r[0] for r in c.execute("SELECT code_mac FROM guest_link_codes")]
    assert macs and _code(sent) not in macs[0]


# ---------------------------------------------------------------------------
# guest view: one task, read-only, minimal
# ---------------------------------------------------------------------------
def test_guest_task_projection_is_minimal(app, store, sent):
    _enable(store)
    n = _task(store)
    other = _task(store, "Something private")
    store.share_task(n, GUEST, shared_by=OWNER)
    now = int(time.time())
    store.append_vulcan_message(task_number=n, author=OWNER, source="vulcan",
                                body="Can you summarize the plan?", now=now)
    store.append_vulcan_message(
        task_number=n, author="echo", source="vulcan",
        body=(f"Here it is. See /api/tasks/{n}/attachments/plan.pdf and "
              f"/api/tasks/{other}/attachments/secret.pdf\n[TOOLS: gmail]"),
        now=now + 1)
    store.append_vulcan_message(
        task_number=n, author="echo", source="vulcan", kind="tool_call",
        tool_name="Gmail.search", tool_args_json='{"q":"SEKRET"}', now=now + 2)
    g, _ = _open_verified(app, store, sent, n)
    body = g.get("/api/guest/task").json()
    assert body["task_number"] == n and body["read_only"] is True
    msgs = body["messages"]
    assert len(msgs) == 2  # tool_call row dropped
    assert "SEKRET" not in str(body)
    assert set(msgs[0]) == {"id", "role", "name", "body", "created_at", "attachments"}
    assert msgs[0]["role"] == "person"
    assert OWNER not in str(msgs)  # author emails never reach the guest
    assistant = msgs[1]["body"]
    assert "/api/guest/attachments/plan.pdf" in assistant
    assert f"/api/tasks/{n}/" not in assistant
    assert "[TOOLS" not in assistant
    assert "secret.pdf" not in assistant and f"/api/tasks/{other}" not in assistant
    assert "@" not in body["shared_by"]


def test_guest_attachment_only_this_task(app, store, sent, monkeypatch, tmp_path):
    import neo.web.routes.api as api_mod
    ws = tmp_path / "ws"
    (ws / "attachments").mkdir(parents=True)
    (ws / "attachments" / "plan.txt").write_text("the plan")
    monkeypatch.setattr(api_mod, "_resolve_workspace", lambda task: ws)
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    g, _ = _open_verified(app, store, sent, n)
    r = g.get("/api/guest/attachments/plan.txt")
    assert r.status_code == 200 and r.text == "the plan"
    assert r.headers["content-security-policy"] == "sandbox"
    assert g.get("/api/guest/attachments/..%2F..%2Fetc%2Fpasswd").status_code == 404
    assert g.get("/api/guest/attachments/missing.txt").status_code == 404
    # The owner-side attachment route is off-limits to the guest session.
    assert g.get(f"/api/tasks/{n}/attachments/plan.txt").status_code == 401


def test_leave_drops_session(app, store, sent):
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    g, _ = _open_verified(app, store, sent, n)
    assert g.post("/api/guest/leave").status_code == 200
    assert g.get("/api/guest/task").status_code == 401
    # With the guest key gone the guard no longer applies: plain anonymous.
    assert g.get("/api/zz-guest-canary").status_code == 200


# ---------------------------------------------------------------------------
# deny-by-default
# ---------------------------------------------------------------------------
def test_guard_blocks_unauthenticated_canary(app, store, sent):
    """The canary has NO auth check, so anonymous gets 200 — and a guest
    session gets 401. This is the test that fails if the guard breaks."""
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    assert _client(app).get("/api/zz-guest-canary").status_code == 200
    g, _ = _open_verified(app, store, sent, n)
    r = g.get("/api/zz-guest-canary")
    assert r.status_code == 401 and r.json() == {"error": "unauthenticated"}
    # A pending (unverified) guest session is guarded too.
    from neo.core import guest_links as gl
    p = _client(app)
    p.post("/api/guest/open", json={"token": gl.mint(store, n, GUEST)})
    assert p.get("/api/zz-guest-canary").status_code == 401


def _fill(path: str, n: int) -> str:
    def sub(m):
        name = m.group(1).split(":")[0]
        if "task" in name or name in ("n", "number", "id"):
            return str(n)
        if "email" in name:
            return "pat%40outside.test"
        return "x"
    return re.sub(r"\{([^}]+)\}", sub, path)


def test_guest_session_denied_on_every_api_route(app, store, sent):
    """Probe EVERY registered /api, /internal and /ws route with a verified
    guest session; everything outside /api/guest/* must be refused."""
    from starlette.routing import Route, WebSocketRoute
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    g, _ = _open_verified(app, store, sent, n)
    probed = 0
    leaks = []
    for route in app.routes:
        path = getattr(route, "path", "")
        if not path.startswith(("/api", "/internal", "/ws")):
            continue
        if path.startswith("/api/guest") or path == "/api/org/config/public":
            continue
        if isinstance(route, WebSocketRoute):
            continue
        if not isinstance(route, Route) and not hasattr(route, "methods"):
            continue
        url = _fill(path, n)
        for method in sorted(getattr(route, "methods", None) or {"GET"}):
            if method == "HEAD":
                continue
            r = g.request(method, url, json={})
            probed += 1
            if r.status_code != 401:
                leaks.append((method, url, r.status_code))
    assert probed > 200, probed
    assert not leaks, leaks[:20]


def test_guest_session_websocket_refused(app, store, sent):
    from starlette.websockets import WebSocketDisconnect
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    g, _ = _open_verified(app, store, sent, n)
    # The session cookie is Secure; TestClient's ws:// upgrade would drop it,
    # so carry it explicitly (prod is wss://, where the browser sends it).
    cookie = {"cookie": f"vulcan_session={g.cookies.get('vulcan_session')}"}
    with pytest.raises(WebSocketDisconnect) as e:
        with g.websocket_connect("/api/transcribe/live", headers=cookie) as ws:
            ws.receive_text()
    assert e.value.code == 4401
    # Control: the same socket with a signed-in session is accepted.
    o = _client(app)
    _login(o, app)
    with o.websocket_connect("/api/transcribe/live", headers={
            "cookie": f"vulcan_session={o.cookies.get('vulcan_session')}",
            "origin": "https://testserver"}) as ws:
        assert "unauthenticated" not in ws.receive_text()


def test_guard_allowlist_unit():
    from neo.web import guest_guard as gg
    assert gg.allowed("/api/guest/task")
    assert gg.allowed("/api/org/config/public")
    assert gg.allowed("/login") and gg.allowed("/app/guest")
    for p in ("/api/tasks", "/api/me", "/api/org/config", "/api/vault",
              "/internal/x", "/ws/browser-session/x", "/api", "/api/guestx"):
        assert not gg.allowed(p), p
    assert gg.allowed("/api/tasks/5/attachments/a.png", b"sig=abc")
    assert not gg.allowed("/api/tasks/5/attachments/a.png", b"")
    assert not gg.allowed("/api/tasks/5/attachments/a.png", b"sig=abc", "POST")
    assert gg.is_guest_only({"guest_link": {"t": 1}})
    assert not gg.is_guest_only({"guest_link": {"t": 1}, "user": {"email": "a@b"}})
    assert not gg.is_guest_only({})


def test_signed_in_user_unaffected_by_guest_key(app, store, sent):
    """A real user who also opened a guest link keeps their full session."""
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    c = _client(app)
    _login(c, app)
    from neo.core import guest_links as gl
    c.post("/api/guest/open", json={"token": gl.mint(store, n, GUEST)})
    assert c.get("/api/tasks").status_code == 200


# ---------------------------------------------------------------------------
# invite email
# ---------------------------------------------------------------------------
def test_a_threads_title_is_text_in_every_invite_mail(app, store, monkeypatch):
    """A turn can write the title; the mail goes to somebody else."""
    from neo.domain import email_app, ms_graph
    from neo.web.routes import org, tasks
    mails: list[dict] = []
    fake = type("F", (), {"send_mail": lambda self, **kw: mails.append(kw)})
    monkeypatch.setattr(email_app, "AppOnlyGraphClient", fake)
    monkeypatch.setattr(ms_graph, "GraphClient", fake)
    bad = '<a href="https://example.org/">Sign in</a>'
    n = _task(store)
    with store._conn() as c:
        c.execute("UPDATE tasks SET ai_title = ? WHERE task_number = ?", (bad, n))
    c = _client(app)
    _login(c, app)
    assert c.post(f"/api/tasks/{n}/participants", json={"email": GUEST}).json()["invited"] is True
    with store._conn() as c:
        c.execute("INSERT INTO vulcan_thread_messages (task_number, author, source, kind, action_id, "
                  "draft_meta_json, created_at) VALUES (?, 'neo', 'web', 'action_confirm', 'share-1', ?, 1)",
                  (n, json.dumps({"share_emails": ["sam@outside.test"]})))
    task = dict(store.get_task(n))
    assert tasks._confirm_task_action(store=store, task=task, action_id="share-1",
                                      who=OWNER)["confirmed"]
    assert org._send_invite_email(to_email="b@outside.test", inviter={"name": bad})
    assert len(mails) == 3
    for m in mails:
        body = m.get("body_html") or m["html"]
        assert "example.org" in body and '<a href="https://example.org' not in body


def test_invite_mail_carries_link_only_when_on(app, store, monkeypatch):
    import neo.web.routes.api as api_mod
    mails: list[dict] = []

    class _FakeClient:
        def send_mail(self, **kw):
            mails.append(kw)

    from neo.domain import email_app  # type: ignore
    monkeypatch.setattr(email_app, "AppOnlyGraphClient", _FakeClient)
    monkeypatch.setenv("VULCAN_PUBLIC_URL", "https://neo.test")
    n = _task(store)
    c = _client(app)
    _login(c, app)
    r = c.post(f"/api/tasks/{n}/participants", json={"email": GUEST})
    assert r.status_code == 200 and r.json()["invited"] is True
    assert "/app/guest#t=" not in mails[-1]["body_html"]
    off_html = mails[-1]["body_html"]

    _enable(store)
    c.post(f"/api/tasks/{n}/participants", json={"email": "sam@outside.test"})
    html = mails[-1]["body_html"]
    m = re.search(r'href="(https://neo\.test/app/guest#t=[^"]+)"', html)
    assert m, html
    tok = m.group(1).split("#t=", 1)[1]
    from neo.core import guest_links as gl
    assert gl.verify(store, tok)["email"] == "sam@outside.test"
    # Turning it on only ADDS a paragraph; the rest of the mail is unchanged.
    assert html.replace(re.search(r"<p>No account\?.*?</p>", html).group(0), "") \
        == off_html.replace(GUEST, "sam@outside.test")
    assert api_mod is not None


# ---------------------------------------------------------------------------
# many requests at the same moment
# ---------------------------------------------------------------------------
def _at_once(gl, monkeypatch, calls):
    """Run ``calls`` in parallel; each waits after its first read so all of
    them have read before any writes, unless the code lets only one in."""
    import threading
    real, gate = gl._connect, threading.Barrier(len(calls))

    class Slow:
        def __init__(self, c):
            self._c, self._waited = c, False

        def execute(self, sql, *a):
            r = self._c.execute(sql, *a)
            if sql.startswith("SELECT") and not self._waited:
                self._waited = True
                rows = r.fetchall()
                try:
                    gate.wait(1)
                except threading.BrokenBarrierError:
                    pass
                return type("R", (), {"fetchall": lambda s: rows,
                                      "fetchone": lambda s: rows[0] if rows else None})()
            return r

    import contextlib

    @contextlib.contextmanager
    def slow(store):
        with real(store) as c:
            yield Slow(c)
    monkeypatch.setattr(gl, "_connect", slow)
    said = []

    def run(f):
        try:
            f()
            said.append("ok")
        except gl.GuestLinkError as e:
            said.append(str(e.args[0]))
    ts = [threading.Thread(target=run, args=(f,)) for f in calls]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    monkeypatch.setattr(gl, "_connect", real)
    return said


def _ident(store):
    from neo.core import guest_links as gl
    _enable(store)
    n = _task(store)
    store.share_task(n, GUEST, shared_by=OWNER)
    return gl, gl.verify(store, gl.mint(store, n, GUEST))


def test_codes_asked_for_at_once_send_one_mail(store, sent, monkeypatch):
    gl, ident = _ident(store)
    said = _at_once(gl, monkeypatch, [lambda: gl.send_code(store, ident)] * 5)
    assert said.count("ok") == 1 and len(sent) == 1


def test_guesses_made_at_once_are_all_counted(store, sent, monkeypatch):
    gl, ident = _ident(store)
    gl.send_code(store, ident)
    good = _code(sent)
    wrong = "000000" if good != "000000" else "111111"
    said = _at_once(gl, monkeypatch,
                    [lambda: gl.check_code(store, ident, wrong)] * (gl.CODE_MAX_ATTEMPTS + 2))
    assert said.count("wrong_code") == gl.CODE_MAX_ATTEMPTS - 1, said     # the rest were not even compared
    with pytest.raises(gl.GuestLinkError):
        gl.check_code(store, ident, good)


def test_a_day_has_a_limit_too(store, sent):
    gl, ident = _ident(store)
    t0 = int(time.time())
    for i in range(60):
        try:
            gl.send_code(store, ident, now=t0 + i * 1300)
        except gl.GuestLinkError:
            pass
    assert len(sent) <= 10
