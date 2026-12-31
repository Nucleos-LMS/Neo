"""Staying signed in with Microsoft.

A phone was repeatedly bounced to sign-in, and every bounce
forced Microsoft's account picker. These pin the fix:
  * a signed-out browser that last used Microsoft is sent through Microsoft
    SILENTLY (prompt=none + login_hint) instead of stopping on /login;
  * a silent try Microsoft can't finish falls back to ONE interactive try
    (hint pre-filled, no picker) and can never loop;
  * the picker survives for "Add account" (already signed in) and ?pick=1;
  * an explicit sign-out clears the hint, so it really signs you out;
  * every 401 logs WHY (absent / bad_signature / expired / no_user).
"""
from __future__ import annotations

import base64
import json
import logging
import os
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import JSONResponse, RedirectResponse  # noqa: E402
from starlette.middleware.sessions import SessionMiddleware  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from neo.web.routes import auth as auth_routes  # noqa: E402
from neo.web import session_diag  # noqa: E402

SECRET = "test-secret-for-stay-signed-in"
EMAIL = "someone@example.com"


class _FakeClient:
    def __init__(self, calls):
        self.calls = calls

    async def authorize_redirect(self, request, redirect_uri, **kw):
        self.calls.append(kw)
        return JSONResponse({"authorize": kw})

    async def authorize_access_token(self, request):
        return {"userinfo": {"preferred_username": EMAIL, "name": "Someone"}}


class _FakeOAuth:
    def __init__(self):
        self.calls = []

    def create_client(self, provider):
        return _FakeClient(self.calls)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("VULCAN_SESSION_SECRET", SECRET)
    # Hermetic: a host MICROSOFT_TENANT_ID pins the tenant
    monkeypatch.delenv("MICROSOFT_TENANT_ID", raising=False)
    # Which directory owns the address is test_redteam_rest's subject.
    from neo.web import ms_tenant
    monkeypatch.setattr(ms_tenant, "may_speak_for", lambda tid, email: True)
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", EMAIL)
    monkeypatch.setattr(auth_routes, "multi_user_enabled", lambda: False)

    def _no_persist(*a, **k):
        raise RuntimeError("not in tests")
    monkeypatch.setattr(auth_routes, "_persist_ms_graph_token", _no_persist)
    from neo.core import org_config as _oc
    monkeypatch.setattr(_oc, "get", lambda *a, **k: None)
    from neo.web.routes import org_config as _voc
    monkeypatch.setattr(_voc, "sign_in_methods",
                        lambda *a, **k: {"password": False, "google": True,
                                         "microsoft": True})

    app = FastAPI()
    app.include_router(auth_routes.router)


    @app.get("/api/whoami")
    def whoami(request: Request):
        u = request.session.get("user")
        if not u:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return {"email": u["email"]}

    app.add_middleware(SessionMiddleware, secret_key=SECRET,
                       session_cookie="vulcan_session", same_site="lax",
                       https_only=True, max_age=14 * 24 * 3600)
    app.add_middleware(session_diag.SessionDiagMiddleware, secret=SECRET,
                       max_age=14 * 24 * 3600)
    from fastapi.responses import HTMLResponse

    class _Templates:   # the page itself is not under test, only whether it renders
        def TemplateResponse(self, request, name, ctx=None, status_code=200):
            return HTMLResponse(name, status_code=status_code)
    app.state.templates = _Templates()
    app.state.oauth = _FakeOAuth()
    app.state.store = None
    c = TestClient(app, base_url="https://testserver")
    c.oauth = app.state.oauth
    return c


def _sign_in(c):
    r = c.get("/auth/microsoft/callback?code=x&state=y", follow_redirects=False)
    assert r.status_code == 302, r.text
    assert c.cookies.get(auth_routes.LOGIN_HINT_COOKIE)
    return r


def _location(r):
    return r.headers["location"]


def test_first_signin_keeps_the_picker_and_sets_a_hint(client):
    r = client.get("/auth/microsoft/login")
    assert r.json()["authorize"] == {"prompt": "select_account"}
    _sign_in(client)
    hint = auth_routes.read_login_hint(
        type("R", (), {"cookies": dict(client.cookies)})())
    assert hint == {"provider": "microsoft", "email": EMAIL}


def test_signed_out_browser_with_hint_goes_straight_to_silent_microsoft(client):
    _sign_in(client)
    client.cookies.delete("vulcan_session")          # what the iPhone did
    r = client.get("/login", follow_redirects=False)
    assert r.status_code == 302
    assert _location(r) == "/auth/microsoft/login?silent=1"
    r = client.get(_location(r))
    assert r.json()["authorize"] == {"prompt": "none", "login_hint": EMAIL}


def test_deep_link_survives_the_silent_hop(client):
    _sign_in(client)
    client.cookies.delete("vulcan_session")
    r = client.get("/login?next=/app/tasks/7", follow_redirects=False)
    assert _location(r) == "/auth/microsoft/login?silent=1"
    client.get(_location(r))
    r = client.get("/auth/microsoft/callback?code=x&state=y", follow_redirects=False)
    assert _location(r) == "/app/tasks/7"


def test_silent_needing_the_user_retries_interactively_once(client):
    _sign_in(client)
    client.cookies.delete("vulcan_session")
    client.get("/auth/microsoft/login?silent=1")
    r = client.get("/auth/microsoft/callback?error=interaction_required&state=y",
                   follow_redirects=False)
    assert _location(r) == "/auth/microsoft/login?interactive=1"
    r = client.get(_location(r))
    # pre-filled, no picker, NOT silent
    assert r.json()["authorize"] == {"login_hint": EMAIL}


def test_interactive_error_never_loops_back_into_a_retry(client):
    _sign_in(client)
    client.cookies.delete("vulcan_session")
    client.get("/auth/microsoft/login?interactive=1")   # no silent flag set
    r = client.get("/auth/microsoft/callback?error=login_required&state=y",
                   follow_redirects=False)
    assert "interactive=1" not in r.headers.get("location", "")


def test_other_silent_refusal_lands_on_manual_login(client):
    _sign_in(client)
    client.cookies.delete("vulcan_session")
    client.get("/auth/microsoft/login?silent=1")
    r = client.get("/auth/microsoft/callback?error=access_denied&state=y",
                   follow_redirects=False)
    assert _location(r) == "/login?manual=1"


@pytest.mark.parametrize("q", ["manual=1", "pick=1", "error=x"])
def test_login_page_does_not_auto_redirect_when_told_not_to(client, q):
    _sign_in(client)
    client.cookies.delete("vulcan_session")
    r = client.get(f"/login?{q}", follow_redirects=False)
    assert r.status_code != 302 or "silent=1" not in _location(r)


def test_add_account_while_signed_in_keeps_the_picker(client):
    _sign_in(client)                                  # session still alive
    r = client.get("/login", follow_redirects=False)
    assert "silent=1" not in r.headers.get("location", "")
    r = client.get("/auth/microsoft/login")
    assert r.json()["authorize"] == {"prompt": "select_account"}


def test_explicit_pick_keeps_the_picker(client):
    _sign_in(client)
    client.cookies.delete("vulcan_session")
    r = client.get("/auth/microsoft/login?pick=1")
    assert r.json()["authorize"] == {"prompt": "select_account"}


def test_sign_out_clears_the_hint(client):
    _sign_in(client)
    r = client.get("/logout", follow_redirects=False)
    assert _location(r) == "/login"
    assert not client.cookies.get(auth_routes.LOGIN_HINT_COOKIE)
    r = client.get("/login", follow_redirects=False)
    assert "silent=1" not in r.headers.get("location", "")


def test_tampered_hint_is_ignored(client):
    client.cookies.set(auth_routes.LOGIN_HINT_COOKIE, "garbage.value",
                       domain="testserver")
    r = client.get("/login", follow_redirects=False)
    assert "silent=1" not in r.headers.get("location", "")


def test_google_hint_does_not_go_silent(client, monkeypatch):
    val = auth_routes.make_login_hint("google", EMAIL)
    client.cookies.set(auth_routes.LOGIN_HINT_COOKIE, val, domain="testserver")
    r = client.get("/login", follow_redirects=False)
    assert "silent=1" not in r.headers.get("location", "")


# --- 401 diagnostics ----------------------------------------------------------

def _cookie_for(sess: dict, secret=SECRET) -> str:
    from itsdangerous import TimestampSigner
    data = base64.b64encode(json.dumps(sess).encode())
    return TimestampSigner(secret).sign(data).decode()


def test_classify():
    age = 14 * 24 * 3600
    assert session_diag.classify(None, SECRET, age) == "absent"
    assert session_diag.classify("x.y.z", SECRET, age) == "bad_signature"
    assert session_diag.classify(_cookie_for({}, "other"), SECRET, age) == "bad_signature"
    assert session_diag.classify(_cookie_for({"a": 1}), SECRET, age) == "no_user"
    assert session_diag.classify(_cookie_for({"user": {"email": EMAIL}}), SECRET, age) == "ok"


def test_401_logs_the_reason_without_the_cookie(client, caplog):
    caplog.set_level(logging.WARNING, logger=session_diag.log.name)
    r = client.get("/api/whoami", headers={"user-agent": "Mozilla/5.0 (iPhone) Safari"})
    assert r.status_code == 401
    line = [m for m in caplog.messages if "session_401" in m][-1]
    assert "reason=absent" in line and "ua=iPhone/safari" in line

    bad = "not-a-real-session-cookie-value"
    client.get("/api/whoami", headers={"cookie": f"vulcan_session={bad}"})
    line = [m for m in caplog.messages if "session_401" in m][-1]
    assert "reason=bad_signature" in line and bad not in line


# --- iOS home-screen app: ALL cookies gone, app storage kept ---
# The session_401 log showed an iPhone cold-launching with cookie_bytes=0
# and hint=no, so the cookie hint above never got a chance. The SPA now keeps
# the account in localStorage and sends it as ?login_hint= on a 401.

def _wipe_all_cookies(c):
    c.cookies.clear()


def test_query_hint_goes_silent_when_every_cookie_is_gone(client):
    _sign_in(client)
    _wipe_all_cookies(client)                       # what iOS actually did
    r = client.get(f"/login?login_hint={EMAIL}", follow_redirects=False)
    assert r.status_code == 302
    assert _location(r) == f"/auth/microsoft/login?silent=1&login_hint={EMAIL}"
    r = client.get(_location(r))
    assert r.json()["authorize"] == {"prompt": "none", "login_hint": EMAIL}


def test_query_hint_silent_success_signs_in_and_restores_the_cookie(client):
    _wipe_all_cookies(client)
    client.get(f"/auth/microsoft/login?silent=1&login_hint={EMAIL}")
    r = client.get("/auth/microsoft/callback?code=x&state=y", follow_redirects=False)
    assert r.status_code == 302
    assert client.cookies.get(auth_routes.LOGIN_HINT_COOKIE)
    assert client.get("/api/whoami").json() == {"email": EMAIL}


def test_query_hint_needing_the_user_retries_once_with_the_hint(client):
    _wipe_all_cookies(client)
    client.get(f"/auth/microsoft/login?silent=1&login_hint={EMAIL}")
    r = client.get("/auth/microsoft/callback?error=login_required&state=y",
                   follow_redirects=False)
    assert _location(r) == f"/auth/microsoft/login?interactive=1&login_hint={EMAIL}"
    r = client.get(_location(r))
    assert r.json()["authorize"] == {"login_hint": EMAIL}   # prefilled, no picker
    r = client.get("/auth/microsoft/callback?error=login_required&state=y",
                   follow_redirects=False)
    assert "interactive=1" not in r.headers.get("location", "")


@pytest.mark.parametrize("bad", [
    "not-an-email", "a@b", "x@evil.com/../", "<script>@x.com",
    "a@b.com&prompt=none", "a\"@b.com", "",
])
def test_malformed_query_hint_is_ignored(client, bad):
    _wipe_all_cookies(client)
    from urllib.parse import quote
    r = client.get(f"/login?login_hint={quote(bad)}", follow_redirects=False)
    assert r.status_code == 200          # the sign-in page, no silent hop


def test_query_hint_does_not_skip_the_picker_when_adding_an_account(client):
    _sign_in(client)                                  # signed in = Add account
    r = client.get(f"/auth/microsoft/login?login_hint=other@example.com")
    assert r.json()["authorize"] == {"prompt": "select_account"}


def test_manual_beats_a_query_hint(client):
    _wipe_all_cookies(client)
    r = client.get(f"/login?manual=1&login_hint={EMAIL}", follow_redirects=False)
    assert r.status_code == 200


def test_cookie_hint_wins_over_query_hint(client):
    _sign_in(client)
    client.cookies.delete("vulcan_session")
    r = client.get("/login?login_hint=other@example.com", follow_redirects=False)
    assert _location(r) == "/auth/microsoft/login?silent=1"
    r = client.get(_location(r))
    assert r.json()["authorize"] == {"prompt": "none", "login_hint": EMAIL}
