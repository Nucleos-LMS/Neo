"""On-device capture receiver (Model A): POST /api/browser-capture/{platform}.

The happy path can't run against a real social session (that would need live
cookies + risk invalidating them), so we monkeypatch the ``social_browser``
module the route imports and assert the wiring: save is called, the IP-binding
probe result is threaded into ``ip_bound``, and every failure mode maps to the
right status. Auth + validation gates are covered against the real route.
"""
import time

import pytest
from fastapi.testclient import TestClient

import neo.web.app as vulcan_app_mod


@pytest.fixture
def vulcan_env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "cap-test.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")


@pytest.fixture
def app(vulcan_env):
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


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


def _login(client, app):
    app.state.oauth = _FakeOAuth({"email": "alex@example.com", "name": "T"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


class _FakeSB:
    """Stand-in for neo.domain.social_browser with scriptable outcomes."""
    PLATFORMS = {"linkedin": {"label": "LinkedIn", "warm_url": "https://x/feed"}}

    def __init__(self, save_result, validate_result=None, validate_raises=False):
        self._save = save_result
        self._validate = validate_result
        self._validate_raises = validate_raises
        self.saved_with = None

    def save_session_cookies(self, platform, cookies, *, user=None):
        # Phase B/G seam: the route passes the signed-in requester so the
        # session lands in THEIR vault. Recorded for assertions.
        self.saved_with = (platform, cookies)
        self.saved_user = user
        return self._save

    def validate_session(self, platform, **kw):
        if self._validate_raises:
            raise RuntimeError("chromium boom")
        return self._validate


def _patch_sb(monkeypatch, fake):
    import neo.web.routes.browser_session as bs
    monkeypatch.setattr(bs, "_social_browser", lambda: fake)


def test_unknown_platform_404(client, app, monkeypatch):
    _patch_sb(monkeypatch, _FakeSB({"ok": True}))
    _login(client, app)
    r = client.post("/api/browser-capture/myspace", json={"cookies": [{"name": "a", "value": "b"}]})
    assert r.status_code == 404


def test_no_cookies_400(client, app, monkeypatch):
    _patch_sb(monkeypatch, _FakeSB({"ok": True}))
    _login(client, app)
    r = client.post("/api/browser-capture/linkedin", json={"cookies": []})
    assert r.status_code == 400


def test_incomplete_login_422(client, app, monkeypatch):
    _patch_sb(monkeypatch, _FakeSB({"ok": False, "missing": ["li_at"]}))
    _login(client, app)
    r = client.post("/api/browser-capture/linkedin", json={"cookies": [{"name": "JSESSIONID", "value": "x"}]})
    assert r.status_code == 422
    assert r.json()["missing"] == ["li_at"]


def test_anonymous_401(client, app, monkeypatch):
    _patch_sb(monkeypatch, _FakeSB({"ok": True}))
    r = client.post("/api/browser-capture/linkedin", json={"cookies": [{"name": "li_at", "value": "x"}]})
    assert r.status_code == 401


def test_happy_path_not_ip_bound(client, app, monkeypatch):
    fake = _FakeSB({"ok": True, "saved": ["li_at", "JSESSIONID"]},
                   validate_result={"logged_in": True, "landed": "x/feed"})
    _patch_sb(monkeypatch, fake)
    _login(client, app)
    r = client.post("/api/browser-capture/linkedin",
                    json={"cookies": [{"name": "li_at", "value": "secret"}]})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["saved"] == ["li_at", "JSESSIONID"]
    assert body["ip_bound"] is False  # session survived server-side replay
    # cookies reached the writer verbatim
    assert fake.saved_with[0] == "linkedin"


def test_happy_path_ip_bound(client, app, monkeypatch):
    fake = _FakeSB({"ok": True, "saved": ["li_at"]},
                   validate_result={"logged_in": False, "landed": "x/login"})
    _patch_sb(monkeypatch, fake)
    _login(client, app)
    r = client.post("/api/browser-capture/linkedin",
                    json={"cookies": [{"name": "li_at", "value": "secret"}]})
    assert r.status_code == 200
    assert r.json()["ip_bound"] is True  # bounced to login from datacenter IP → Model B


def test_probe_error_leaves_ip_bound_unknown(client, app, monkeypatch):
    fake = _FakeSB({"ok": True, "saved": ["li_at"]}, validate_raises=True)
    _patch_sb(monkeypatch, fake)
    _login(client, app)
    r = client.post("/api/browser-capture/linkedin",
                    json={"cookies": [{"name": "li_at", "value": "secret"}]})
    assert r.status_code == 200
    assert r.json()["ip_bound"] is None  # never a false negative on a probe crash
