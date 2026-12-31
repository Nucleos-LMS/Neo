"""Pin the web app CSP header against silent re-loosening.

Once, we shipped a hotfix that loosened the nginx CSP to admit
``unsafe-eval`` + ``unsafe-inline`` so the Alpine.js kebab menu would
work (ticket: the CSP / UX tech-debt cleanup origin commit).

This module pins that the response Content-Security-Policy header — set
at the app layer by ``CSPMiddleware`` so it survives nginx drift — does
NOT contain those directives in ``script-src``. If the migration to
@alpinejs/csp regresses, the dashboard breaks loudly here instead of
silently degrading the security posture in production.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402


class _FakeOAuthClient:
    def __init__(self, userinfo): self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo): self.userinfo = userinfo

    def create_client(self, name): return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def web_app(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "v.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "m-id")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "m-secret")
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))

    import neo.web.app as web_app_mod
    importlib.reload(web_app_mod)
    return web_app_mod.create_app()


@pytest.fixture
def client(web_app):
    return TestClient(web_app, base_url="https://testserver")


def _login(client, app):
    app.state.oauth = _FakeOAuth({"email": "alex@example.com", "name": "Test"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _csp_for(response) -> str:
    csp = response.headers.get("Content-Security-Policy") or ""
    assert csp, (
        "Web response missing Content-Security-Policy header — "
        "CSPMiddleware must stamp it at the app layer so direct uvicorn "
        "traffic still gets the same guarantee as proxied traffic."
    )
    return csp


def _script_src(csp: str) -> str:
    """Pluck the script-src directive (or default-src as fallback) out
    of a Content-Security-Policy header string. Whitespace-tolerant."""
    for directive in csp.split(";"):
        d = directive.strip()
        if d.startswith("script-src "):
            return d
    # Fall back to default-src if no script-src is set; browsers do the
    # same.
    for directive in csp.split(";"):
        d = directive.strip()
        if d.startswith("default-src "):
            return d
    return ""


def test_integrations_response_csp_forbids_unsafe_eval(client, web_app):
    _login(client, web_app)
    r = client.get("/integrations")
    assert r.status_code == 200, r.text
    src = _script_src(_csp_for(r))
    assert "'unsafe-eval'" not in src, (
        f"script-src must not admit 'unsafe-eval' (Alpine.js CSP-safe "
        f"build removes the need). Got: {src!r}"
    )


def test_integrations_response_csp_forbids_unsafe_inline(client, web_app):
    _login(client, web_app)
    r = client.get("/integrations")
    assert r.status_code == 200, r.text
    src = _script_src(_csp_for(r))
    assert "'unsafe-inline'" not in src, (
        f"script-src must not admit 'unsafe-inline' (inline scripts are "
        f"extracted to /static/js/*.js). Got: {src!r}"
    )


def test_login_response_csp_forbids_unsafe_eval_or_inline(client):
    """The unauthenticated login page must carry the same posture —
    that's the easiest XSS vector since no session is needed to hit it.
    """
    r = client.get("/login")
    assert r.status_code == 200, r.text
    src = _script_src(_csp_for(r))
    assert "'unsafe-eval'" not in src and "'unsafe-inline'" not in src, (
        f"login page script-src must not admit unsafe-eval/inline. "
        f"Got: {src!r}"
    )


def test_csp_does_not_admit_unpkg(client):
    """script-src must NOT allow https://unpkg.com:
    a third-party CDN in script-src lets any XSS load an
    arbitrary npm package as script. Alpine is vendored under /static/js.
    """
    r = client.get("/login")
    src = _script_src(_csp_for(r))
    assert "unpkg" not in src, (
        f"script-src must not allow unpkg. Got: {src!r}"
    )
