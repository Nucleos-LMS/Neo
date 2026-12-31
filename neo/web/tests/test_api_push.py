"""Unit tests for the Web Push /api layer (neo/web/routes/push.py).

Covers:
  * GET /api/push/pubkey degrades to {"enabled": false} when VAPID keys /
    pywebpush are absent (the default hermetic state).
  * POST /api/push/subscribe is auth-gated (401 anonymous) and persists a
    subscription for the signed-in user (roundtrips through the store).
  * notify_user is a graceful no-op (returns 0, never raises) when push infra
    is absent.

Hermetic: throwaway SQLite Store + fake OAuth session, matching test_api_chat.
No pywebpush install and no VAPID env vars, so this exercises the
degrade-gracefully path that ships by default.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402


class _FakeOAuthClient:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    def create_client(self, name: str):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def vulcan_env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "push-test.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    # Explicitly ensure no VAPID keys leak in from the environment.
    monkeypatch.delenv("VAPID_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("VAPID_PRIVATE_KEY", raising=False)
    return {"db_path": tmp_path / "push-test.db"}


@pytest.fixture
def app(vulcan_env):
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


@pytest.fixture
def store(app):
    return app.state.store


def _login(client, app, email: str = "alex@example.com"):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def test_pubkey_disabled_without_keys(client):
    r = client.get("/api/push/pubkey", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    assert r.json() == {"enabled": False}


def test_subscribe_requires_auth(client):
    r = client.post(
        "/api/push/subscribe",
        headers={"accept": "application/json"},
        json={"endpoint": "https://x/1", "keys": {"p256dh": "a", "auth": "b"}},
    )
    assert r.status_code == 401
    assert r.json()["error"] == "unauthenticated"


def test_subscribe_persists(client, app, store):
    _login(client, app)
    r = client.post(
        "/api/push/subscribe",
        headers={"accept": "application/json"},
        json={
            "endpoint": "https://push.example/ep-1",
            "keys": {"p256dh": "p256key", "auth": "authkey"},
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    subs = store.list_push_subscriptions_for_user("alex@example.com")
    assert len(subs) == 1
    assert subs[0]["endpoint"] == "https://push.example/ep-1"


def test_subscribe_missing_fields_400(client, app):
    _login(client, app)
    r = client.post(
        "/api/push/subscribe",
        headers={"accept": "application/json"},
        json={"endpoint": "https://x/1"},  # no keys
    )
    assert r.status_code == 400
    assert r.json()["error"] == "missing_fields"


def test_notify_user_graceful_noop(store):
    """No pywebpush / VAPID keys → returns 0 and never raises, even with a
    subscription present."""
    from neo.web.routes.push import notify_user

    store.upsert_push_subscription(
        user_email="alex@example.com",
        endpoint="https://push.example/ep-1",
        p256dh="a", auth="b", ua=None, now=0,
    )
    assert notify_user(store, "alex@example.com", "T", "B", url="/tasks/1") == 0
    assert notify_user(store, None, "T", "B") == 0


# --- POST /api/push/test: the setup card's "Send test notification" ---------

def test_test_push_requires_auth(client):
    r = client.post("/api/push/test", headers={"accept": "application/json"})
    assert r.status_code == 401


def test_test_push_reports_disabled_without_keys(client, app):
    _login(client, app)
    r = client.post("/api/push/test", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": False, "enabled": False, "sent": 0}


def test_test_push_goes_only_to_the_requester(client, app, monkeypatch):
    """No recipient parameter: a body naming someone else is ignored, and the
    one push goes to the session's own email. Rate-limited per user."""
    from neo.web.routes import push as push_mod
    monkeypatch.setattr(push_mod, "push_enabled", lambda: True)
    monkeypatch.setattr(push_mod, "_last_test_push", {})
    calls = []
    monkeypatch.setattr(push_mod, "notify_user",
                        lambda store, owner, title, body, url="/":
                        calls.append(owner) or 1)
    _login(client, app)
    r = client.post("/api/push/test", headers={"accept": "application/json"},
                    json={"email": "someone-else@example.com"})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "enabled": True, "sent": 1}
    assert calls == ["alex@example.com"]
    r2 = client.post("/api/push/test", headers={"accept": "application/json"})
    assert r2.status_code == 429, "a second click inside the floor is refused"
    assert calls == ["alex@example.com"]
