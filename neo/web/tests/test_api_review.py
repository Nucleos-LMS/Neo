"""Tests for the per-task review data store (GET/POST /api/tasks/{n}/review/{name}).

Same fixture shape as test_api_chat.py: real create_app(), forged allowlist
session via a fake OAuth client, isolated state DB + workspace base in tmp.
"""
from __future__ import annotations

import time

import pytest
from starlette.testclient import TestClient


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
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "review-test.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path / "workspaces"))
    return {}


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


def _seed_task(store):
    now = int(time.time())
    number, _ = store.get_or_create_task(
        thread_ts=f"thr-{now}",
        session_uuid="sess-review",
        conversation_id="conv-1",
        local_task_id="1",
        user_message="review candidates",
        now=now,
        task_kind="dm_claude",
    )
    return number


def test_review_401_when_anonymous(client, store):
    n = _seed_task(store)
    assert client.get(f"/api/tasks/{n}/review/deck").status_code == 401
    assert client.post(f"/api/tasks/{n}/review/deck", json={}).status_code == 401


def test_review_roundtrip(client, app, store):
    _login(client, app)
    n = _seed_task(store)
    # missing name -> 404
    assert client.get(f"/api/tasks/{n}/review/progress").status_code == 404
    # save then read back
    payload = {"decisions": {"5": {"d": "yes", "r": 8, "n": "strong AI"}}, "updated": 123}
    r = client.post(f"/api/tasks/{n}/review/progress", json=payload)
    assert r.status_code == 200 and r.json()["ok"] is True
    r = client.get(f"/api/tasks/{n}/review/progress")
    assert r.status_code == 200
    assert r.json() == payload
    # overwrite wins
    client.post(f"/api/tasks/{n}/review/progress", json={"updated": 456})
    assert client.get(f"/api/tasks/{n}/review/progress").json() == {"updated": 456}


def test_review_rejects_bad_input(client, app, store):
    _login(client, app)
    n = _seed_task(store)
    # invalid JSON body
    r = client.post(
        f"/api/tasks/{n}/review/progress",
        content=b"{nope",
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 400
    # unknown task
    assert client.get("/api/tasks/999999/review/progress").status_code == 404
    # name that sanitizes to nothing
    assert client.get(f"/api/tasks/{n}/review/...").status_code == 404
