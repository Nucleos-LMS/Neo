"""Unit tests for message reactions (neo/web/routes/api.py + neo/core/storage.py).

Mirrors test_api_chat.py's hermetic setup: a throwaway SQLite Store, a fake
OAuth client to forge the allowlist session, no real Claude run.
"""
from __future__ import annotations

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
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "reactions-test.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    return {"db_path": tmp_path / "reactions-test.db"}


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


_seed_counter = 0


def _seed_task_with_message(store, *, user_message="Hi Neo"):
    global _seed_counter
    _seed_counter += 1
    now = int(time.time())
    number, _ = store.get_or_create_task(
        thread_ts=f"thr-{now}-{_seed_counter}",
        session_uuid="sess-abc",
        conversation_id=f"conv-{_seed_counter}",
        local_task_id="1",
        user_message=user_message,
        now=now,
        task_kind="dm_claude",
    )
    msg_id = store.append_vulcan_message(
        task_number=number, author="echo", source="vulcan",
        body="Here you go", now=now + 1,
    )
    return number, msg_id


def test_reactions_endpoints_401_when_anonymous(client, store):
    n, m = _seed_task_with_message(store)
    r = client.post(f"/api/tasks/{n}/messages/{m}/reactions", json={"emoji": "👍"})
    assert r.status_code == 401
    r = client.get(f"/api/tasks/{n}/reactions?ids={m}")
    assert r.status_code == 401
    r = client.get("/api/emojis/recent")
    assert r.status_code == 401


def test_toggle_reaction_add_then_remove(client, app, store):
    _login(client, app)
    n, m = _seed_task_with_message(store)

    r = client.post(f"/api/tasks/{n}/messages/{m}/reactions", json={"emoji": "👍"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["added"] is True
    assert body["reactions"] == [
        {"emoji": "👍", "count": 1, "reactors": ["alex@example.com"], "mine": True},
    ]

    # Same (user, emoji) again toggles it OFF.
    r = client.post(f"/api/tasks/{n}/messages/{m}/reactions", json={"emoji": "👍"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["added"] is False
    assert body["reactions"] == []


def test_toggle_reaction_rejects_message_from_another_task(client, app, store):
    _login(client, app)
    n1, _ = _seed_task_with_message(store, user_message="first")
    n2, m2 = _seed_task_with_message(store, user_message="second")
    # m2 belongs to n2, not n1.
    r = client.post(f"/api/tasks/{n1}/messages/{m2}/reactions", json={"emoji": "👍"})
    assert r.status_code == 404


def test_toggle_reaction_rejects_bad_emoji(client, app, store):
    _login(client, app)
    n, m = _seed_task_with_message(store)
    r = client.post(f"/api/tasks/{n}/messages/{m}/reactions", json={"emoji": ""})
    assert r.status_code == 400
    r = client.post(
        f"/api/tasks/{n}/messages/{m}/reactions",
        json={"emoji": "not an emoji at all"},
    )
    assert r.status_code == 400


def test_multiple_reactors_aggregate_and_mine_is_per_viewer(client, app, store):
    _login(client, app, email="alex@example.com")
    n, m = _seed_task_with_message(store)
    client.post(f"/api/tasks/{n}/messages/{m}/reactions", json={"emoji": "🎉"})

    # A second reactor on the SAME message/emoji: the store call directly
    # (no second allowlisted login needed for this unit test) — aggregation
    # is a storage-layer concern the route just surfaces.
    store.toggle_reaction(
        message_id=m, task_number=n, reactor="other@example.com",
        emoji="🎉", now=int(time.time()),
    )
    r = client.get(f"/api/tasks/{n}/reactions?ids={m}")
    assert r.status_code == 200, r.text
    rows = r.json()["reactions"][str(m)]
    assert len(rows) == 1
    assert rows[0]["count"] == 2
    assert set(rows[0]["reactors"]) == {"alex@example.com", "other@example.com"}
    assert rows[0]["mine"] is True  # viewer is alex


def test_reactions_appear_in_task_detail_and_poll(client, app, store):
    _login(client, app)
    n, m = _seed_task_with_message(store)
    client.post(f"/api/tasks/{n}/messages/{m}/reactions", json={"emoji": "😂"})

    r = client.get(f"/api/tasks/{n}", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    msgs = {msg["id"]: msg for msg in r.json()["messages"]}
    assert msgs[m]["reactions"] == [
        {"emoji": "😂", "count": 1, "reactors": ["alex@example.com"], "mine": True},
    ]

    r = client.get(f"/api/tasks/{n}/messages?since=0")
    assert r.status_code == 200, r.text
    poll = r.json()
    assert poll["reactions_version"] >= 1
    polled = {msg["id"]: msg for msg in poll["messages"]}
    assert polled[m]["reactions"][0]["emoji"] == "😂"


def test_recent_emojis_defaults_then_reflects_usage(client, app, store):
    _login(client, app)
    r = client.get("/api/emojis/recent")
    assert r.status_code == 200, r.text
    defaults = r.json()["emojis"]
    assert "👍" in defaults  # Slack-classic default before any usage

    n, m = _seed_task_with_message(store)
    for _ in range(3):
        client.post(f"/api/tasks/{n}/messages/{m}/reactions", json={"emoji": "🔥"})
        client.post(f"/api/tasks/{n}/messages/{m}/reactions", json={"emoji": "🔥"})
    # net: one add (even count of toggles cancels out) — use an odd count.
    client.post(f"/api/tasks/{n}/messages/{m}/reactions", json={"emoji": "🔥"})

    r = client.get("/api/emojis/recent")
    assert r.json()["emojis"][0] == "🔥"
