"""iOS app sign-in through the native auth sheet (Apple M1b).

Google refuses OAuth inside an embedded WebView and the Capacitor shell sends
off-host pages to Safari, so the iOS app runs the provider sign-in in an
ASWebAuthenticationSession and hands the session back to its WebView. These
pin the handoff (neo/web/native_auth.py) with TWO cookie jars, exactly like the
device: the WebView and the auth sheet never share cookies.
"""
from __future__ import annotations

import html
import os
import re
from pathlib import Path
import sys
from urllib.parse import parse_qs, urlparse

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import HTMLResponse, JSONResponse  # noqa: E402
from starlette.middleware.sessions import SessionMiddleware  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from neo.web import native_auth  # noqa: E402
from neo.web.routes import auth as auth_routes  # noqa: E402

SECRET = "test-secret-for-native-ios"
EMAIL = "someone@example.com"
GO = {"X-Neo-App-Return": "1"}
IOS_UA = "Mozilla/5.0 (iPhone) AppleWebKit/605.1.15 NeoApp-iOS"


class _FakeClient:
    async def authorize_redirect(self, request, redirect_uri, **kw):
        return JSONResponse({"authorize": kw, "redirect_uri": str(redirect_uri)})

    async def authorize_access_token(self, request):
        return {"userinfo": {"email": EMAIL, "name": "Someone"}}


class _FakeOAuth:
    def create_client(self, provider):
        return _FakeClient()


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("VULCAN_SESSION_SECRET", SECRET)
    # Hermetic: a host MICROSOFT_TENANT_ID pins the tenant
    monkeypatch.delenv("MICROSOFT_TENANT_ID", raising=False)
    # Which directory owns the address is test_redteam_rest's subject.
    from neo.web import ms_tenant
    monkeypatch.setattr(ms_tenant, "may_speak_for", lambda tid, email: True)
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", EMAIL)
    monkeypatch.setattr(auth_routes, "multi_user_enabled", lambda: False)
    monkeypatch.setattr(auth_routes, "_persist_google_token", lambda *a, **k: None)
    monkeypatch.setattr(auth_routes, "_persist_ms_graph_token", lambda *a, **k: None)
    from neo.web.routes import tasks as _tasks
    monkeypatch.setattr(_tasks, "notify_connection_restored", lambda *a, **k: None)
    from neo.core import org_config as _oc
    monkeypatch.setattr(_oc, "get", lambda *a, **k: None)
    from neo.web.routes import org_config as _voc
    monkeypatch.setattr(_voc, "sign_in_methods",
                        lambda *a, **k: {"password": False, "google": True, "microsoft": True})

    a = FastAPI()
    a.include_router(auth_routes.router)

    @a.get("/api/whoami")
    def whoami(request: Request):
        u = request.session.get("user")
        return {"email": u["email"]} if u else JSONResponse({}, status_code=401)

    a.add_middleware(SessionMiddleware, secret_key=SECRET, session_cookie="vulcan_session",
                     same_site="lax", https_only=True)
    ctx = {}

    class _Templates:
        def TemplateResponse(self, request, name, c=None, status_code=200):
            ctx.clear()
            ctx.update(c or {})
            return HTMLResponse(name, status_code=status_code)
    a.state.templates = _Templates()
    a.state.oauth = _FakeOAuth()
    a.state.store = None
    a.ctx = ctx
    return a


def _jar(app, ua=IOS_UA):
    return TestClient(app, base_url="https://testserver", headers={"user-agent": ua})


def _sheet_signin(app, nonce, provider="google"):
    """The auth sheet's own jar: native-start -> provider -> callback."""
    sheet = _jar(app, ua="Mozilla/5.0 (iPhone) Safari")
    r = sheet.get(f"/auth/{provider}/native-start?n={nonce}", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith(f"/auth/{provider}/login")
    r = sheet.get(f"/auth/{provider}/callback?code=x&state=y", follow_redirects=False)
    return sheet, r


def test_full_handoff_signs_in_the_webview_not_the_sheet(app):
    web = _jar(app)
    begun = web.post("/auth/native/begin", headers=GO).json()
    sheet, r = _sheet_signin(app, begun["nonce"])
    scheme, answer = _answer(r)
    assert scheme == begun["callback_scheme"]
    assert f"<b>{EMAIL}</b>" in r.text and "Continue in Neo" in r.text
    code = answer["code"][0]
    # The sheet's Safari jar is NOT left signed in to Neo.
    assert sheet.get("/api/whoami").status_code == 401
    assert web.get("/api/whoami").status_code == 401
    r = web.get(f"/auth/native/redeem?code={code}", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/app/"
    assert web.get("/api/whoami").json() == {"email": EMAIL}
    assert web.cookies.get(auth_routes.LOGIN_HINT_COOKIE)


def _answer(r):
    """What the page's button hands to the app: (scheme, parameters)."""
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store", r.text
    links = [u for u in _addresses(r) if "://auth/complete" in u]
    assert len(links) == 1, r.text
    u = urlparse(links[0])
    assert (u.netloc, u.path) == ("auth", "/complete")
    return u.scheme, parse_qs(u.query)


def _addresses(r):
    """Every address an answer can send its browser to."""
    return [r.headers.get("location", "")] + [
        html.unescape(u) for u in re.findall(r'(?:href|data-app-href)="([^"]*)"', r.text)]


@pytest.mark.parametrize("ua", ["Mozilla/5.0 (iPhone) Safari", "Mozilla/5.0 (Macintosh) Safari",
                                "Mozilla/5.0 (Windows NT 10.0) Chrome", "Mozilla/5.0 (Linux; Android 15) Chrome"])
@pytest.mark.parametrize("provider", ["google", "microsoft"])
def test_a_mailed_sign_in_link_gives_nobody_a_session(app, provider, ua):
    """Someone begins a sign-in and sends its link to a person, who finishes it
    in an ordinary browser. An app on that device that claimed neo:// (any app
    may) catches what the browser is sent to, and passes it to the beginner."""
    beginner = _jar(app)
    begun = beginner.post("/auth/native/begin", headers=GO).json()
    person = _jar(app, ua=ua)
    person.get(f"/auth/{provider}/native-start?n={begun['nonce']}", follow_redirects=False)
    r = person.get(f"/auth/{provider}/callback?code=x&state=y", follow_redirects=False)
    for u in _addresses(r):
        if u.lower().startswith("neo:"):
            for code in parse_qs(urlparse(u).query).get("code", []):
                beginner.get(f"/auth/native/redeem?code={code}", follow_redirects=False)
    assert beginner.get("/api/whoami").status_code == 401


def test_every_attempt_answers_on_its_own_unguessable_scheme(app):
    web = _jar(app)
    got = [web.post("/auth/native/begin", headers=GO).json() for _ in range(3)]
    schemes = {g["callback_scheme"] for g in got}
    assert len(schemes) == 3
    assert all(re.fullmatch(r"neo-[0-9a-f]{40}", x) for x in schemes)
    # not something the nonce in the link gives away
    assert not any(g["callback_scheme"][4:] in g["nonce"] for g in got)


def test_the_answer_names_this_server(app):
    """The app compares this with the server it asked."""
    nonce = _jar(app).post("/auth/native/begin", headers=GO).json()["nonce"]
    _, r = _sheet_signin(app, nonce)
    _, q = _answer(r)
    assert q["iss"] == ["https://testserver"] and len(q["code"]) == 1


def test_an_attempt_ends_after_a_while(app, monkeypatch):
    """Too short a time for anyone to publish an app that claims its scheme,
    and an abandoned link does not wait for a later sign-in."""
    web, sheet = _jar(app), _jar(app, ua="Mozilla/5.0 (iPhone) Safari")
    nonce = web.post("/auth/native/begin", headers=GO).json()["nonce"]
    assert sheet.get(f"/auth/google/native-start?n={nonce}", follow_redirects=False).status_code == 302
    real = native_auth.time.time
    monkeypatch.setattr(native_auth.time, "time", lambda: real() + native_auth.ATTEMPT_MAX_AGE + 2)
    r = sheet.get("/auth/google/callback?code=x&state=y", follow_redirects=False)
    assert r.status_code == 400 and "too long" in r.text
    assert not [u for u in _addresses(r) if "://auth" in u]
    assert sheet.get(f"/auth/google/native-start?n={nonce}", follow_redirects=False).status_code == 400
    # the next sign-in there is an ordinary one
    r = sheet.get("/auth/google/callback?code=x&state=y", follow_redirects=False)
    assert r.headers["location"] == "/app/"


def test_an_old_copy_of_the_page_is_told_at_once(app):
    """It would wait on neo:// for ever. Refused, it opens /login, whose script
    address is new, so an app already installed needs no update."""
    r = _jar(app).post("/auth/native/begin")
    assert r.status_code == 409 and "nonce" not in r.json()
    html_ = (Path(auth_routes.__file__).resolve().parents[1] / "templates" / "login.html").read_text()
    assert "/app/native-auth.js?v=4" in html_


@pytest.mark.parametrize("ua", ["Mozilla/5.0 (Windows NT 10.0) Chrome", "Mozilla/5.0 (Linux; Android 15) Chrome",
                                "Mozilla/5.0 (X11; Linux x86_64) Firefox", ""])
def test_other_systems_are_never_given_the_address(app, ua):
    nonce = _jar(app).post("/auth/native/begin", headers=GO).json()["nonce"]
    r = _jar(app, ua=ua).get(f"/auth/google/native-start?n={nonce}", follow_redirects=False)
    assert r.status_code == 400 and "iPhone or iPad" in r.text
    # nor by a browser that says one thing at the start and another at the end
    p = _jar(app, ua="Mozilla/5.0 (iPhone) Safari")
    p.get(f"/auth/google/native-start?n={nonce}", follow_redirects=False)
    p.headers["user-agent"] = ua
    r = p.get("/auth/google/callback?code=x&state=y", follow_redirects=False)
    assert r.status_code == 400 and "://auth" not in r.text


def test_an_ipad_that_says_mac_is_told_apart_on_the_page(app):
    nonce = _jar(app).post("/auth/native/begin", headers=GO).json()["nonce"]
    p = _jar(app, ua="Mozilla/5.0 (Macintosh) Safari")
    p.get(f"/auth/google/native-start?n={nonce}", follow_redirects=False)
    r = p.get("/auth/google/callback?code=x&state=y", follow_redirects=False)
    assert ' href="neo' not in r.text and 'data-app-href="neo-' in r.text and " hidden>" in r.text
    # the page's script is a file: this app's rules allow no other kind
    assert '<script src="/static/js/app-return.js" defer></script>' in r.text
    js = (Path(auth_routes.__file__).resolve().parents[1] / "static" / "js" / "app-return.js").read_text()
    assert "navigator.maxTouchPoints > 1" in js


def test_code_is_single_use(app):
    web = _jar(app)
    nonce = web.post("/auth/native/begin", headers=GO).json()["nonce"]
    _, r = _sheet_signin(app, nonce)
    code = _answer(r)[1]["code"][0]
    web.get(f"/auth/native/redeem?code={code}", follow_redirects=False)
    # The nonce is spent: a second code for the SAME nonce, in the SAME
    # WebView, is refused (the active identity is not replaced by it).
    _, r2 = _sheet_signin(app, nonce)
    code2 = _answer(r2)[1]["code"][0]
    r = web.get(f"/auth/native/redeem?code={code2}", follow_redirects=False)
    assert r.headers["location"] == "/login?manual=1"
    other = _jar(app)
    r = other.get(f"/auth/native/redeem?code={code}", follow_redirects=False)
    assert r.headers["location"] == "/login?manual=1"
    assert other.get("/api/whoami").status_code == 401


def test_code_cannot_be_planted_in_another_webview(app):
    """Login CSRF: an attacker's code is useless in a WebView that did not begin it."""
    attacker = _jar(app)
    a_nonce = attacker.post("/auth/native/begin", headers=GO).json()["nonce"]
    _, r = _sheet_signin(app, a_nonce)
    code = _answer(r)[1]["code"][0]
    victim = _jar(app)
    victim.post("/auth/native/begin", headers=GO)            # victim began its own sign-in
    r = victim.get(f"/auth/native/redeem?code={code}", follow_redirects=False)
    assert r.headers["location"] == "/login?manual=1"
    assert victim.get("/api/whoami").status_code == 401
    fresh = _jar(app)                            # or never began one at all
    r = fresh.get(f"/auth/native/redeem?code={code}", follow_redirects=False)
    assert r.headers["location"] == "/login?manual=1"


def test_forged_and_expired_codes_are_refused(app, monkeypatch):
    web = _jar(app)
    nonce = web.post("/auth/native/begin", headers=GO).json()["nonce"]
    r = web.get("/auth/native/redeem?code=not-a-code", follow_redirects=False)
    assert r.headers["location"] == "/login?manual=1"
    code = native_auth.mint_code({"email": EMAIL}, nonce)
    assert native_auth.redeem_code(code, nonce) is not None
    assert native_auth.redeem_code(code, nonce, max_age=-1) is None
    assert native_auth.redeem_code(code, "x" * 40) is None
    assert native_auth.redeem_code(code, native_auth.new_nonce()) is None
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "a-different-secret")
    assert native_auth.redeem_code(code, nonce) is None
    monkeypatch.delenv("VULCAN_SESSION_SECRET")
    assert native_auth.mint_code({"email": EMAIL}, nonce) is None


def test_native_start_rejects_bad_input(app):
    sheet = _jar(app)
    assert sheet.get("/auth/github/native-start?n=" + "a" * 32).status_code == 404
    assert sheet.get("/auth/google/native-start?n=short").status_code == 400
    assert sheet.get("/auth/google/native-start").status_code == 400
    # well formed, but not made here
    assert sheet.get("/auth/google/native-start?n=" + "a" * 80, follow_redirects=False).status_code == 400


def test_plain_web_signin_is_unchanged(app):
    web = _jar(app, ua="Mozilla/5.0 (Macintosh) Chrome")
    r = web.get("/auth/google/callback?code=x&state=y", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/app/"
    assert web.get("/api/whoami").json() == {"email": EMAIL}


def test_login_page_loads_the_native_script_only_in_the_ios_app(app):
    _jar(app).get("/login?manual=1")
    assert app.ctx["native_app"] is True
    _jar(app, ua="Mozilla/5.0 (iPhone) Safari").get("/login?manual=1")
    assert app.ctx["native_app"] is False
    html = (Path(auth_routes.__file__).resolve().parents[1] / "templates" / "login.html").read_text()
    i = html.index("{% if native_app %}")
    assert "/app/native-auth.js" in html[i:html.index("{% endif %}", i)]


def test_ios_app_never_takes_the_silent_server_hop(app):
    # Sign in on the web once so a Microsoft hint cookie exists...
    web = _jar(app, ua="Mozilla/5.0 (iPhone) Safari")
    web.get("/auth/microsoft/callback?code=x&state=y", follow_redirects=False)
    hint = web.cookies.get(auth_routes.LOGIN_HINT_COOKIE)
    assert hint
    web.cookies.delete("vulcan_session")
    r = web.get("/login", follow_redirects=False)
    assert r.status_code == 302                  # browser: silent hop, as before
    ios = _jar(app)
    ios.cookies.set(auth_routes.LOGIN_HINT_COOKIE, hint)
    r = ios.get("/login", follow_redirects=False)
    assert r.status_code == 200                  # app: render, buttons go native


# --- the three halves must agree on two strings -------------------------------
_REPO = Path(__file__).resolve().parents[3]


def test_login_script_is_a_stable_vite_entry():
    tpl = (_REPO / "neo" / "web" / "templates" / "login.html").read_text()
    assert "/app/native-auth.js" in tpl
    vite = (_REPO / "web" / "vite.config.ts").read_text()
    assert "'native-auth': 'src/native/nativeAuthEntry.ts'" in vite
    assert "'native-auth.js'" in vite
    swift = (_REPO / "web" / "native-auth-session" / "ios" / "NeoAuthSessionPlugin.swift").read_text()
    assert 'jsName = "NeoAuthSession"' in swift
    ts = (_REPO / "web" / "src" / "native" / "nativeAuth.ts").read_text()
    assert "NeoAuthSession" in ts and "/^neo-[0-9a-f]{40}$/" in ts
    # the installed apps' own rule for a scheme accepts what the server makes
    rule = re.search(r'range\(of: "(\^[^"]+\$)"', swift).group(1)
    assert re.fullmatch(rule, native_auth.new_scheme())


def test_login_script_never_boots_the_spa():
    """/app/native-auth.js imported main-<hash>.js.

    main.tsx reached nativeAuth through a dynamic import(), so the bundler put
    the namespace helper in the MAIN chunk and the /login page's script began
    by importing the whole SPA. In the iOS app the SPA's first /api call got a
    401, api.ts sent the page to /login, and the signed-out screen reloaded
    about every 300 ms. The bundle graph itself is checked by
    web/src/native/nativeAuthBundle.test.ts (a real vite build); this pins the
    two source facts that keep it clean.
    """
    main = (_REPO / "web" / "src" / "main.tsx").read_text()
    assert not re.search(r"import\(\s*['\"]\./native/nativeAuth['\"]\s*\)", main), (
        "main.tsx must import nativeAuth statically: a dynamic import() makes "
        "native-auth.js depend on the SPA's main chunk")
    entry = (_REPO / "web" / "src" / "native" / "nativeAuthEntry.ts").read_text()
    ts = (_REPO / "web" / "src" / "native" / "nativeAuth.ts").read_text()
    picker = (_REPO / "web" / "src" / "native" / "serverChoice.ts").read_text()
    imports = re.findall(r"^\s*import\s[^\n]*?from\s+['\"]([^'\"]+)['\"]",
                         entry + "\n" + ts + "\n" + picker, re.M)
    # serverChoice.ts ("Use a different server") rides the same
    # bundle and must be just as self-contained: it imports nothing.
    assert imports == ["./nativeAuth", "./serverChoice"], (
        f"native-auth.js must stay self-contained, imports: {imports}")
    assert "import(" not in ts and "import(" not in picker


# --- the answer only Neo's own app can receive ----------------------

APP = "https://signed.example.com/neo-app/return"
SIGNED = {**GO, "X-Neo-App-Return-To": APP}


@pytest.fixture(autouse=True)
def _this_server_knows_the_signed_app(monkeypatch):
    monkeypatch.setenv("NEO_APP_RETURN_ADDRESS", APP)


def test_no_address_is_built_in(monkeypatch):
    monkeypatch.delenv("NEO_APP_RETURN_ADDRESS")
    assert native_auth.return_addresses() == [] and native_auth.return_to(APP) == ""


def _https_answer(r):
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store", r.text
    links = [u for u in _addresses(r) if u]
    app_links = [u for u in links if "code=" in u]
    assert len(app_links) == 1 and not [u for u in links if u.startswith("neo")], links
    u = urlparse(app_links[0])
    # Behind "#", so the browser never sends it to that host.
    assert f"{u.scheme}://{u.netloc}{u.path}" == APP and not u.query
    return parse_qs(u.fragment)


def test_an_app_signed_for_the_address_is_answered_only_there(app):
    web = _jar(app)
    begun = web.post("/auth/native/begin", headers=SIGNED).json()
    assert begun["callback_url"] == APP and "callback_scheme" not in begun
    _, r = _sheet_signin(app, begun["nonce"])
    q = _https_answer(r)
    assert q["iss"] == ["https://testserver"]
    assert _jar(app).get(f"/auth/native/redeem?code={q['code'][0]}",
                         follow_redirects=False).headers["location"].startswith("/login")
    r = web.get(f"/auth/native/redeem?code={q['code'][0]}", follow_redirects=False)
    assert r.headers["location"] == "/app/" and web.get("/api/whoami").json() == {"email": EMAIL}


@pytest.mark.parametrize("asked", ["https://evil.test/neo-app/return", APP + "/", APP + "#", APP + "?x", APP.upper(),
                                   "http" + APP[5:], "neo", "", APP + "," + APP])
def test_no_app_can_name_an_address_of_its_own(app, monkeypatch, asked):
    head = {**GO, "X-Neo-App-Return-To": asked}
    begun = _jar(app).post("/auth/native/begin", headers=head).json()
    assert "callback_url" not in begun and begun["callback_scheme"].startswith("neo-")
    monkeypatch.setenv("NEO_APP_RETURN", "https")
    assert "nonce" not in _jar(app).post("/auth/native/begin", headers=head).json()


@pytest.mark.parametrize("word", ["https", "HTTPS ", "htps", "newer", "0"])
def test_a_server_can_refuse_apps_that_cannot_prove_themselves(app, monkeypatch, word):
    old = _jar(app).post("/auth/native/begin", headers=GO).json()["nonce"]
    monkeypatch.setenv("NEO_APP_RETURN", word)
    r = _jar(app).post("/auth/native/begin", headers=GO)
    assert r.status_code == 409 and r.json() == {"error": "app_too_old"}
    # nor is one that was begun before the switch answered after it
    _, r = _sheet_signin(app, old)
    assert r.status_code == 400 and not [u for u in _addresses(r) if "code=" in u]
    begun = _jar(app).post("/auth/native/begin", headers=SIGNED).json()
    _https_answer(_sheet_signin(app, begun["nonce"])[1])


def test_the_kind_of_answer_cannot_be_changed_in_the_link(app):
    n = _jar(app).post("/auth/native/begin", headers=SIGNED).json()["nonce"]
    old = _jar(app).post("/auth/native/begin", headers=GO).json()["nonce"]
    head, bare = n.split("-")
    for forged in (bare, f"{head}-{old}", "h" + "0" * 16 + "-" + bare, n[:-1], n + "-"):
        assert not native_auth.valid_nonce(forged)
    assert native_auth.valid_nonce(n) and native_auth.valid_nonce(old)


def test_people_who_sign_their_own_app_name_its_address(app, monkeypatch):
    own = "https://app.example.org/neo-app/return"
    monkeypatch.setenv("NEO_APP_RETURN_ADDRESS", f"{own}, {APP}, javascript:x, https://user@x.test/a, https://x.test")
    assert native_auth.return_addresses() == [own, APP]
    begun = _jar(app).post("/auth/native/begin", headers={**GO, "X-Neo-App-Return-To": own}).json()
    assert begun["callback_url"] == own
    # An address taken off the list ends what was begun for it.
    monkeypatch.delenv("NEO_APP_RETURN_ADDRESS")
    _, r = _sheet_signin(app, begun["nonce"])
    assert r.status_code == 400 and not [u for u in _addresses(r) if "code=" in u]


def test_an_address_that_cannot_be_used_is_said_in_the_log(monkeypatch, caplog):
    from neo.web import native_auth
    native_auth._known.cache_clear()
    monkeypatch.setenv("NEO_APP_RETURN_ADDRESS", "https://app.example.org/neo-app/return, http://typo.example.org/x, "
                       "https://app.example.org/other-path, https://App.example.org/neo-app/return")
    with caplog.at_level("WARNING"):
        assert native_auth.return_addresses() == ["https://app.example.org/neo-app/return"]
        native_auth.return_addresses()
    assert caplog.text.count("3 of 4 addresses") == 1


def test_one_answer_in_two_windows_at_once(app):
    """The phone that asked and somebody else's, with the same code at the same moment."""
    import threading
    web, other = _jar(app), _jar(app)
    nonce = web.post("/auth/native/begin", headers=GO).json()["nonce"]
    other.post("/auth/native/begin", headers=GO)
    _, r = _sheet_signin(app, nonce)
    code, gate, went = _answer(r)[1]["code"][0], threading.Barrier(2, timeout=20), {}

    def redeem(name, jar):
        gate.wait()
        went[name] = jar.get(f"/auth/native/redeem?code={code}", follow_redirects=False).headers["location"]
    jobs = [threading.Thread(target=redeem, args=a) for a in (("web", web), ("other", other))]
    [j.start() for j in jobs]
    [j.join(30) for j in jobs]
    assert went == {"web": "/app/", "other": "/login?manual=1"}
    assert web.get("/api/whoami").json() == {"email": EMAIL} and other.get("/api/whoami").status_code == 401
