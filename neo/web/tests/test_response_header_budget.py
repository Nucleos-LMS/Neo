"""Response-header budget.

Once, ``GET /auth/google/connect/google_personal`` sent 5116 header
bytes; nginx's default ``proxy_buffer_size`` (one 4 KB page) answered "upstream
sent too big header" and the member saw a 502. An earlier change shrank that one
route. These tests pin the CLASS shut without touching nginx:

  1. every ``/auth/*/connect/*`` redirect, with a long login_hint, a long
     return path, a 5-account roster and abandoned sign-ins in the session,
     fits the budget ON ITS OWN (the guard never has to step in);
  2. ``HeaderBudgetMiddleware`` (outermost on the real app) drops an oversize
     non-session Set-Cookie so the response fits, and never touches the
     session cookie or Location;
  3. NEW installs' nginx configs carry the 16k headroom.

Paths are relative to this file (tests import the tree they live in).
"""
from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path
from urllib.parse import quote

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

pytest.importorskip("authlib")

from neo.web import header_budget  # noqa: E402
from neo.web.header_budget import HeaderBudgetMiddleware  # noqa: E402

PRIMARY = "owner@example.com"
MEMBER = "devon.example@example.com"
ROSTER = [f"person{i}.example@example.com" for i in range(4)] + [MEMBER]
HEADER_BUDGET = 3500  # nginx's default proxy buffer is one 4 KB page
# A realistic worst case: a long personal address at a long org domain.
LONG_HINT = ("firstname.middlename.lastname.secondsurname+neo-connect"
             "@mail.long-department-subdomain-for-testingxx.example")
LONG_NEXT = ("/app/tasks/4323?tab=connections&panel=google&from=connect-card"
             "&return=" + "x" * 300)


def _wire_bytes(resp) -> int:
    """Header lines as nginx reads them, plus status line/Date/Server slack."""
    return 96 + sum(len(k) + len(v) + 4 for k, v in resp.headers.raw)


def _set_cookie_names(resp) -> list[str]:
    return [v.decode("latin-1").split("=", 1)[0]
            for k, v in resp.headers.raw if k.lower() == b"set-cookie"]


# ---------------------------------------------------------------------------
# fixtures (mirrors test_fix_connect_flow.py)
# ---------------------------------------------------------------------------

@pytest.fixture
def env(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", ",".join([PRIMARY, *ROSTER]))
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use")
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_PRIMARY_USER", PRIMARY)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "m-id")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "m-secret")
    monkeypatch.setenv("MICROSOFT_TENANT_ID", "common")
    monkeypatch.delenv("NEO_HEADER_BUDGET_BYTES", raising=False)
    from neo.core import connections
    monkeypatch.setattr(connections, "_primary", lambda: PRIMARY)
    from neo.web.routes import tasks as tasks_routes
    monkeypatch.setattr(tasks_routes, "notify_connection_restored",
                        lambda app, **kw: None)
    return {"creds": creds}


@pytest.fixture
def app(env):
    import neo.web.app as m
    return m.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


class _FakeClient:
    def __init__(self, token):
        self.token = token

    async def authorize_access_token(self, request):
        return dict(self.token)


class _FakeOAuth:
    def __init__(self, token):
        self.token = token

    def create_client(self, name):
        return _FakeClient(self.token)


def _sign_in(client, app, email):
    token = {"access_token": f"at-{email}", "token_type": "Bearer",
             "expires_in": 3599, "scope": "openid email profile",
             "userinfo": {"email": email, "name": email.split("@")[0]}}
    real = app.state.oauth
    app.state.oauth = _FakeOAuth(token)
    try:
        r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    finally:
        app.state.oauth = real
    assert r.status_code == 302, r.text


def _offline_metadata(oauth):
    meta = {
        "google": {"authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
                   "token_endpoint": "https://oauth2.googleapis.com/token",
                   "jwks_uri": "https://www.googleapis.com/oauth2/v3/certs",
                   "issuer": "https://accounts.google.com"},
        "microsoft": {"authorization_endpoint":
                      "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
                      "token_endpoint":
                      "https://login.microsoftonline.com/common/oauth2/v2.0/token",
                      "jwks_uri": "https://login.microsoftonline.com/common/discovery/v2.0/keys",
                      "issuer": "https://login.microsoftonline.com/common/v2.0"},
    }
    for name, m in meta.items():
        c = oauth.create_client(name)
        c.server_metadata.update(m)
        c.server_metadata["_loaded_at"] = time.time()


def _heavy_session(client, app):
    """The shape: a long return path stashed while signed out, a
    5-account roster, then an abandoned Microsoft AND Google sign-in."""
    client.get(f"/login?next={quote(LONG_NEXT, safe='')}", follow_redirects=False)
    for email in ROSTER:  # MEMBER last -> active
        _sign_in(client, app, email)
    _offline_metadata(app.state.oauth)
    for url in ("/auth/microsoft/login?interactive=1", "/auth/google/login?interactive=1"):
        r = client.get(url, follow_redirects=False)
        assert r.status_code == 302, (url, r.text[:300])


def _connect_routes(app) -> set[str]:
    return {getattr(r, "path", "") for r in app.routes
            if getattr(r, "path", "").startswith("/auth/")
            and "/connect/" in getattr(r, "path", "")}


# ---------------------------------------------------------------------------
# 1. Every connect redirect fits on its own
# ---------------------------------------------------------------------------

def test_every_connect_route_is_covered(app):
    """A new /auth/<x>/connect/<y> route must be added to the budget test."""
    assert _connect_routes(app) <= {"/auth/google/connect/{slug}"}, (
        "new /auth/*/connect/* route: add it to "
        "test_every_google_connect_redirect_fits_the_budget"
    )


def test_every_google_connect_redirect_fits_the_budget(client, app, caplog, monkeypatch):
    from neo.web.routes.auth import GOOGLE_CONNECT_TARGETS, GOOGLE_PERSONAL_SCOPE_CHOICES
    slugs = sorted(GOOGLE_CONNECT_TARGETS)
    assert {"google_personal", "google_youtube", "google_admin"} <= set(slugs)
    # Org slots are super-admin only; let this requester through so every
    # slug produces its real Google redirect rather than a refusal page.
    from neo.web.routes import auth as auth_routes
    monkeypatch.setattr(auth_routes, "_connect_requester_may_use_org_slot",
                        lambda request, email: True)
    _heavy_session(client, app)
    all_scopes = ",".join(GOOGLE_PERSONAL_SCOPE_CHOICES)
    caplog.set_level(logging.WARNING, logger="neo.web.header_budget")
    seen = {}
    for slug in slugs:
        url = (f"/auth/google/connect/{slug}?login_hint={quote(LONG_HINT)}"
               f"&scopes={quote(all_scopes)}")
        for _ in range(3):  # retries must not grow the cookie
            r = client.get(url, follow_redirects=False)
        assert r.status_code == 302, (slug, r.status_code, r.text[:200])
        assert r.headers["location"].startswith("https://accounts.google.com/"), slug
        seen[slug] = _wire_bytes(r)
        assert seen[slug] < HEADER_BUDGET, f"{slug}: {seen[slug]} header bytes"
    print("\nHEADER_BYTES", seen)
    # Fitting on its own means the guard never had to step in.
    assert not [rec for rec in caplog.records if rec.name == "neo.web.header_budget"], (
        [rec.getMessage() for rec in caplog.records]
    )


def test_long_login_hint_reaches_google(client, app):
    _sign_in(client, app, MEMBER)
    _offline_metadata(app.state.oauth)
    r = client.get(f"/auth/google/connect/google_personal?login_hint={quote(LONG_HINT)}",
                   follow_redirects=False)
    assert r.status_code == 302
    assert quote(LONG_HINT, safe="") in r.headers["location"]
    assert _wire_bytes(r) < HEADER_BUDGET


# ---------------------------------------------------------------------------
# 2. The guard
# ---------------------------------------------------------------------------

BIG = "v" * 5000


def _toy_app(**mw_kwargs):
    async def huge(request):
        resp = RedirectResponse("https://accounts.google.com/o/oauth2/v2/auth?state=s",
                                status_code=302)
        resp.set_cookie("vulcan_session", "s" * 600, path="/", httponly=True)
        resp.set_cookie("prefs_blob", BIG, path="/")
        resp.set_cookie("small_one", "ok", path="/")
        return resp

    async def huge_session(request):
        resp = Response("x")
        resp.set_cookie("vulcan_session", "s" * 4000, path="/")
        return resp

    async def plain(request):
        resp = Response("x", headers={"x-thing": "1"})
        resp.set_cookie("a", "b")
        return resp

    inner = Starlette(routes=[Route("/huge", huge), Route("/huge-session", huge_session),
                              Route("/plain", plain)])
    return HeaderBudgetMiddleware(inner, **mw_kwargs)


def test_guard_drops_the_oversize_cookie_and_keeps_session_and_location(caplog):
    caplog.set_level(logging.WARNING, logger="neo.web.header_budget")
    c = TestClient(_toy_app(budget=HEADER_BUDGET), base_url="https://testserver")
    r = c.get("/huge", follow_redirects=False)
    assert r.status_code == 302
    names = _set_cookie_names(r)
    assert "prefs_blob" not in names
    assert "vulcan_session" in names and "small_one" in names
    assert r.headers["location"].startswith("https://accounts.google.com/")
    assert _wire_bytes(r) < HEADER_BUDGET
    msgs = " | ".join(rec.getMessage() for rec in caplog.records)
    assert "GET /huge" in msgs and "prefs_blob" in msgs, msgs


def test_guard_never_strips_the_session_cookie(caplog):
    caplog.set_level(logging.WARNING, logger="neo.web.header_budget")
    c = TestClient(_toy_app(budget=HEADER_BUDGET), base_url="https://testserver")
    r = c.get("/huge-session")
    assert "vulcan_session" in _set_cookie_names(r)
    assert any(rec.levelno == logging.ERROR for rec in caplog.records)


def test_guard_leaves_small_responses_alone(caplog):
    caplog.set_level(logging.WARNING, logger="neo.web.header_budget")
    c = TestClient(_toy_app(budget=HEADER_BUDGET), base_url="https://testserver")
    r = c.get("/plain")
    assert _set_cookie_names(r) == ["a"] and r.headers["x-thing"] == "1"
    assert not caplog.records


def test_trim_headers_unit():
    hdrs = [(b"location", b"/x"), (b"set-cookie", b"vulcan_session=" + b"s" * 1000),
            (b"set-cookie", b"big=" + b"b" * 3000), (b"set-cookie", b"mid=" + b"m" * 200)]
    out, dropped = header_budget.trim_headers(hdrs, 3500, frozenset({b"vulcan_session"}))
    assert dropped == [b"big"]
    assert (b"location", b"/x") in out and len(out) == 3
    assert header_budget.header_bytes(out) <= 3500
    same, none = header_budget.trim_headers(out, 3500, frozenset({b"vulcan_session"}))
    assert same is out and none == []
    # Location (or any non-cookie header) is never a candidate, even when it
    # is the biggest thing in the response and the budget cannot be met.
    loc = (b"location", b"https://accounts.google.com/?" + b"q" * 3000)
    hdrs = [loc, (b"content-type", b"text/html"), (b"set-cookie", b"x=" + b"y" * 200),
            (b"set-cookie", b"vulcan_session=" + b"s" * 300)]
    out, dropped = header_budget.trim_headers(hdrs, 1000, frozenset({b"vulcan_session"}))
    assert dropped == [b"x"]
    assert loc in out and (b"content-type", b"text/html") in out
    assert any(v.startswith(b"vulcan_session=") for _, v in out)


def test_real_app_has_the_guard_outermost(client, app, caplog):
    """create_app wires the guard; a route that sets a huge cookie is trimmed."""
    assert app.user_middleware[0].cls is HeaderBudgetMiddleware, (
        "HeaderBudgetMiddleware must be the LAST add_middleware (outermost)")

    async def huge(request: Request):
        resp = RedirectResponse("/app/", status_code=302)
        resp.set_cookie("prefs_blob", BIG, path="/")
        return resp

    app.add_api_route("/__header_budget_probe", huge, methods=["GET"])
    caplog.set_level(logging.WARNING, logger="neo.web.header_budget")
    r = client.get("/__header_budget_probe", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/app/"
    assert "prefs_blob" not in _set_cookie_names(r)
    assert _wire_bytes(r) < HEADER_BUDGET
    assert any("/__header_budget_probe" in rec.getMessage() for rec in caplog.records)


# ---------------------------------------------------------------------------
# 3. New installs get nginx headroom
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("rel", ["neo/install/nginx-neo.conf",
                                 "neo/install/nginx-neo-public.conf.tmpl"])
def test_shipped_nginx_proxy_blocks_have_header_headroom(rel):
    text = (ROOT / rel).read_text()
    assert "proxy_buffer_size 16k;" in text
    assert "proxy_buffers 8 16k;" in text
    assert "large_client_header_buffers 4 16k;" in text


def test_acme_template_has_client_header_headroom():
    text = (ROOT / "neo/install/nginx-neo-acme.conf.tmpl").read_text()
    assert "large_client_header_buffers 4 16k;" in text
