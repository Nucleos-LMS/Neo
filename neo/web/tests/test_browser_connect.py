"""The in-chat browser-connect "open" endpoint — the connect card's Connect tap.

Pins the contract: the sign-in window ALWAYS opens as the streamed
window on the device the user is chatting from; the runtime picker only chooses
which Chrome backs the stream. The old "desktop mode" (pop a real Chrome window
on the bridge Mac) is gone — from a phone that window opened on a screen across
the room and looked like nothing happened. An explicitly pinned device that
isn't reachable must 409, never silently fall back.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

import neo.web.routes.browser_session as bs  # noqa: E402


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
def vulcan_env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "bc-test.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")


@pytest.fixture
def app(vulcan_env):
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email="alex@example.com"):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _open(client, runtime):
    return client.post("/api/browser-connect/airbnb/open", json={"runtime": runtime})


def test_open_requires_auth(client):
    assert _open(client, "auto").status_code == 401


def test_open_always_streams_never_desktop(client, app, monkeypatch):
    """Even with a live bridge, "open" hands back the stream URL — the window
    renders on the device the user is on, backed by the chosen Chrome."""
    _login(client, app)
    monkeypatch.setattr(
        bs, "_device_for",
        lambda requester, runtime=None: {"label": "Owners-Mac-mini.local", "cdp_url": "https://t.example"},
    )
    r = _open(client, "Owners-Mac-mini.local")
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True
    assert d["mode"] == "stream"
    assert d["url"] == "/browser-session/airbnb?runtime=Owners-Mac-mini.local"


def test_open_pinned_offline_device_409s(client, app, monkeypatch):
    """A pinned device with no live tunnel is an answer, not a fallback."""
    _login(client, app)
    monkeypatch.setattr(bs, "_device_for", lambda requester, runtime=None, **_k: None)
    r = _open(client, "Ghost-Mac.local")
    assert r.status_code == 409, r.text
    assert r.json()["error"] == "device_offline"


@pytest.mark.parametrize("runtime", ["auto", "vps"])
def test_open_auto_and_vps_stream_without_bridge(client, app, monkeypatch, runtime):
    _login(client, app)
    monkeypatch.setattr(bs, "_device_for", lambda requester, runtime=None, **_k: None)
    r = _open(client, runtime)
    assert r.status_code == 200
    d = r.json()
    assert d["mode"] == "stream"
    assert d["url"].endswith(f"?runtime={runtime}")
