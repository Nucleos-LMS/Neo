"""The guards that close the high-severity findings.

1.   Attachments are served on the APP origin. A scriptable file opened in a
     tab ran as this origin with the viewer's session. Scriptable non-HTML
     types are now served in an opaque-origin CSP sandbox, every attachment
     carries nosniff, and a mailbox-supplied content type can no longer turn a
     ".png" draft attachment into inline text/html.
2.   Error pages echoed request data into HTMLResponse unescaped (no login
     needed on /auth/*). Every interpolation is html.escape'd now.
Root CSP allowed https://unpkg.com in script-src, which turned any HTML
     injection into script execution (unpkg serves any npm package). Dropped;
     Alpine is vendored under /static/js/.
3.   Any member's paired desktop could post iMessage self-chat rows that ran
     as the primary user, and the permission check failed OPEN. The relay now
     requires the device to belong to the iMessage owner and fails closed.

Hermetic: throwaway state DB, fake OAuth, no network. Paths are relative to
this file so the promotion gate measures the candidate tree.
"""
from __future__ import annotations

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

ALEX = "alex@example.com"      # primary user + task owner
MEMBER = "member@example.com"  # an ordinary member
SECRET = "test-secret-do-not-use-in-prod"
XSS = "<script>alert(1)</script>"


class _FakeOAuthClient:
    def __init__(self, userinfo, fail=None):
        self.userinfo = userinfo
        self.fail = fail

    async def authorize_access_token(self, request):
        if self.fail:
            raise Exception(self.fail)
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo, fail=None):
        self.userinfo = userinfo
        self.fail = fail

    def create_client(self, name):
        return _FakeOAuthClient(self.userinfo, self.fail)


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "redteam.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ALEX},{MEMBER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", SECRET)
    monkeypatch.setenv("VULCAN_PUBLIC_URL", "https://echo.example.test")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    return tmp_path


@pytest.fixture
def app(env):
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


def _client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email):
    app.state.oauth = _FakeOAuth({"email": email, "name": email.split("@")[0]})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    return r


# --- Attachments ---------------------------------------------------------


@pytest.fixture
def task(app, env, monkeypatch):
    import neo.web.routes.api as api_mod
    import neo.web.routes.tasks as tasks_mod

    ws = lambda t: env / f"task-{t['task_number']}"  # noqa: E731
    monkeypatch.setattr(api_mod, "_resolve_workspace", ws)
    monkeypatch.setattr(tasks_mod, "_resolve_workspace", ws)
    now = int(time.time())
    n, _ = app.state.store.get_or_create_task(
        thread_ts=f"thr-{now}", session_uuid="s", conversation_id="c",
        local_task_id="1", user_message="files", now=now,
        task_kind="dm_claude", owner_email=ALEX,
    )
    d = env / f"task-{n}" / "attachments"
    d.mkdir(parents=True)
    (d / "evil.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg"><script>fetch("/api/me")</script></svg>')
    (d / "evil.xml").write_text("<x/>")
    (d / "app.js").write_text("console.log(1)")
    (d / "rubric.pdf").write_bytes(b"%PDF-1.4 fake")
    (d / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    return n


def _get_as_owner(app, task, name):
    c = _client(app)
    _login(c, app, ALEX)
    r = c.get(f"/api/tasks/{task}/attachments/{name}")
    assert r.status_code == 200, r.text
    return r


@pytest.mark.parametrize("name", ["evil.svg", "evil.xml", "app.js"])
def test_scriptable_attachments_are_served_in_an_opaque_origin_sandbox(app, task, name):
    r = _get_as_owner(app, task, name)
    csp = r.headers.get("content-security-policy", "")
    tokens = csp.split(";")[0].split()
    assert tokens[:1] == ["sandbox"], csp
    assert "allow-scripts" in tokens
    # The whole point: without allow-same-origin the page is an opaque origin
    # and cannot read /api/* or send the session cookie.
    assert "allow-same-origin" not in csp
    assert r.headers.get("x-content-type-options") == "nosniff"


@pytest.mark.parametrize("name", ["rubric.pdf", "chart.png"])
def test_media_is_not_sandboxed_but_is_nosniff(app, task, name):
    """A sandboxed document cannot host Chrome's PDF viewer, so plain media
    keeps the app policy; nosniff stops a mislabelled byte stream from being
    sniffed into HTML."""
    r = _get_as_owner(app, task, name)
    assert not r.headers.get("content-security-policy", "").startswith("sandbox")
    assert r.headers.get("x-content-type-options") == "nosniff"


def test_draft_attachment_cannot_be_html_behind_an_image_name():
    import neo.web.routes.api as api_mod

    r = api_mod._attachment_response("invoice.png", "text/html", b"<script>x</script>")
    assert r.media_type == "image/png"
    assert r.headers["x-content-type-options"] == "nosniff"

    r = api_mod._attachment_response("logo.png", "image/svg+xml", b"<svg/>")
    assert r.media_type == "image/png"

    r = api_mod._attachment_response("page.html", "text/html", b"<script>x</script>")
    assert r.headers["content-disposition"].startswith("attachment")
    assert r.headers["x-content-type-options"] == "nosniff"

    r = api_mod._attachment_response("a.pdf", "application/pdf", b"%PDF")
    assert r.headers["content-disposition"].startswith("inline")
    assert r.media_type == "application/pdf"


def test_a_type_that_only_calls_itself_a_picture_is_downloaded():
    """A browser opens every +xml type as a page of Neo that can run a script."""
    import neo.web.routes.api as api_mod
    page = b'<r><h:script xmlns:h="http://www.w3.org/1999/xhtml" src="x.js"/></r>'
    for ct in ("image/x+xml", "IMAGE/X+XML; charset=utf-8", "image/svg+xml",
               "image/svg", "image/xml", "image/", "image/anything"):
        r = api_mod._attachment_response("drawing", ct, page)
        assert r.headers["Content-Disposition"].startswith("attachment"), ct
        assert r.media_type == ct or r.media_type == "application/octet-stream"
        # A picture's name does not carry the type along.
        r = api_mod._attachment_response("logo.png", ct, page)
        assert r.media_type == "image/png", ct
    for ct in ("image/png", "image/jpeg", "image/gif", "image/webp", "image/heic"):
        r = api_mod._attachment_response("photo", ct, b"x")
        assert r.headers["Content-Disposition"].startswith("inline"), ct
        assert r.media_type == ct



# --- root cause: no off-origin script host -------------------------------------


def test_app_csp_has_no_unpkg_and_no_off_origin_script_host():
    import neo.web.app as app_mod

    for policy in (app_mod.CONTENT_SECURITY_POLICY, app_mod.SITE_PREVIEW_CSP):
        script_src = re.search(r"script-src ([^;]*)", policy).group(1)
        assert "unpkg" not in script_src, policy
        assert "https:" not in script_src and "http:" not in script_src, policy


def test_live_responses_carry_the_unpkg_free_csp(app):
    r = _client(app).get("/login")
    assert "unpkg" not in r.headers.get("content-security-policy", "")


def test_base_template_loads_the_vendored_alpine_that_exists():
    base = (_REPO_ROOT / "neo" / "web" / "templates" / "base.html").read_text()
    m = re.search(r'src="/static/(js/alpine-csp[^"]+\.js)"', base)
    assert m, "base.html must load the vendored Alpine CSP build"
    vendored = _REPO_ROOT / "neo" / "web" / "static" / m.group(1)
    assert vendored.is_file() and vendored.stat().st_size > 10_000


# --- Reflected XSS on /auth/* ---------------------------------------------


def test_unknown_provider_is_escaped(app):
    r = _client(app).get("/auth/%3Cimg%20src%3Dx%20onerror%3Dalert(1)%3E/login")
    assert r.status_code == 404
    assert "<img" not in r.text
    assert "&lt;img src=x" in r.text


def test_oauth_handshake_error_is_escaped(app):
    app.state.oauth = _FakeOAuth({"email": ALEX}, fail=f"mismatching_state: {XSS}")
    r = _client(app).get("/auth/google/callback?error=x", follow_redirects=False)
    assert r.status_code == 400, r.text
    assert XSS not in r.text
    assert "&lt;script&gt;" in r.text


@pytest.mark.parametrize("svc", ["notion", "readai"])
def test_provider_error_params_are_escaped(app, svc):
    c = _client(app)
    _login(c, app, ALEX)
    r = c.get(f"/auth/{svc}/callback", params={"error": XSS, "error_description": XSS})
    assert r.status_code == 400, r.text
    assert XSS not in r.text
    assert r.text.count("&lt;script&gt;") == 2


def test_approval_page_escapes_title_and_body():
    import neo.web.routes.approvals as ap

    r = ap._page(XSS, XSS)
    assert XSS not in r.body.decode()


# --- IMessage relay is the owner's device only, fail closed ---------------


@pytest.fixture
def im(monkeypatch):
    import neo.core.device_control as device_control
    import neo.web.org_settings as org_settings
    import neo.web.routes.browser_session as bs
    import neo.web.routes.imessage as im_mod

    devices = {
        "owner-token": {"device_id": "d-owner", "owner": ALEX.upper()},
        "member-token": {"device_id": "d-member", "owner": MEMBER},
    }
    monkeypatch.setattr(bs, "_auth_device", lambda s: devices.get(s))
    monkeypatch.setattr(org_settings, "primary_user_email", lambda **k: ALEX)
    monkeypatch.setattr(device_control, "allowed", lambda dev, cap: True)
    monkeypatch.setattr(im_mod.imessages, "pending_outbound", lambda: [
        {"id": 1, "chat_guid": "g", "handle": "+15550100", "body": "private"}])
    acks = []
    monkeypatch.setattr(im_mod.imessages, "mark_outbound",
                        lambda i, ok, error="": acks.append(i))
    im_mod._acks = acks
    return im_mod


def test_the_owners_device_is_accepted(im):
    assert im._authed({"secret": "owner-token"}) is True
    r = im._outbox_sync({"secret": "owner-token"})
    assert r.status_code == 200


def test_a_members_paired_device_is_refused(im):
    assert im._authed({"secret": "member-token"}) is False


def test_a_members_device_cannot_read_or_ack_the_outbox(im):
    r = im._outbox_sync({"secret": "member-token", "ack": [{"id": 1, "ok": True}]})
    assert r.status_code == 401
    assert b"private" not in r.body
    assert im._acks == [], "a refused device must not suppress pending texts"


def test_a_members_device_cannot_post_self_chat_turns(im, monkeypatch):
    dispatched = []
    monkeypatch.setattr(im, "_dispatch_self_chat_turn",
                        lambda *a, **k: dispatched.append(a))
    monkeypatch.setattr(im.imessages, "record_messages", lambda m: [
        {"guid": "x", "is_self_chat": 1, "is_from_me": 1, "body": "do it"}])
    r = im._inbound_sync(None, {"secret": "member-token", "messages": [{"guid": "x"}]})
    assert r.status_code == 401
    assert dispatched == []


def test_permission_check_failure_fails_closed(im, monkeypatch):
    import neo.core.device_control as device_control

    def boom(*a, **k):
        raise RuntimeError("db locked")

    monkeypatch.setattr(device_control, "allowed", boom)
    assert im._authed({"secret": "owner-token"}) is False


def test_unresolvable_owner_fails_closed(im, monkeypatch):
    import neo.web.org_settings as org_settings

    monkeypatch.setattr(org_settings, "primary_user_email", lambda **k: "")
    assert im._authed({"secret": "owner-token"}) is False


def test_device_auth_exception_fails_closed(im, monkeypatch):
    import neo.web.routes.browser_session as bs

    def boom(s):
        raise RuntimeError("devices file unreadable")

    monkeypatch.setattr(bs, "_auth_device", boom)
    assert im._authed({"secret": "owner-token"}) is False
