"""Unit tests for message thumbs feedback (the debugging widget —
neo/web/routes/api.py + neo/core/storage.py message_feedback).

Mirrors test_api_reactions.py's hermetic setup: a throwaway SQLite Store, a
fake OAuth client to forge the allowlist session, no real Claude run.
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
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "feedback-test.db"))
    monkeypatch.setenv(
        "VULCAN_ALLOWED_EMAILS", "alex@example.com,boss@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    return {"db_path": tmp_path / "feedback-test.db"}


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


def _seed_task_with_message(store, *, user_message="Hi Neo",
                            reply="Here you go", owner_email=None):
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
        owner_email=owner_email,
    )
    msg_id = store.append_vulcan_message(
        task_number=number, author="echo", source="vulcan",
        body=reply, now=now + 1,
    )
    return number, msg_id


def test_feedback_endpoints_401_when_anonymous(client, store):
    n, m = _seed_task_with_message(store)
    r = client.post(f"/api/tasks/{n}/messages/{m}/feedback",
                    json={"verdict": "up"})
    assert r.status_code == 401
    r = client.get("/api/feedback")
    assert r.status_code == 401


def test_set_replace_and_toggle_off(client, app, store):
    _login(client, app)
    n, m = _seed_task_with_message(store)

    r = client.post(f"/api/tasks/{n}/messages/{m}/feedback",
                    json={"verdict": "up"})
    assert r.status_code == 200, r.text
    assert r.json()["feedback"] == [
        {"rater": "alex@example.com", "verdict": "up", "mine": True},
    ]

    # The opposite verdict REPLACES (one verdict per rater per message).
    r = client.post(f"/api/tasks/{n}/messages/{m}/feedback",
                    json={"verdict": "down"})
    assert r.json()["feedback"] == [
        {"rater": "alex@example.com", "verdict": "down", "mine": True},
    ]

    # Repeating the stored verdict toggles it off.
    r = client.post(f"/api/tasks/{n}/messages/{m}/feedback",
                    json={"verdict": "down"})
    assert r.json()["feedback"] == []


def test_feedback_rejects_bad_verdict_and_foreign_message(client, app, store):
    _login(client, app)
    n1, _ = _seed_task_with_message(store, user_message="first")
    n2, m2 = _seed_task_with_message(store, user_message="second")
    r = client.post(f"/api/tasks/{n2}/messages/{m2}/feedback",
                    json={"verdict": "sideways"})
    assert r.status_code == 400
    # m2 belongs to n2, not n1 — the caller-supplied id is pinned to the task.
    r = client.post(f"/api/tasks/{n1}/messages/{m2}/feedback",
                    json={"verdict": "up"})
    assert r.status_code == 404


def test_feedback_appears_in_task_detail(client, app, store):
    _login(client, app)
    n, m = _seed_task_with_message(store)
    client.post(f"/api/tasks/{n}/messages/{m}/feedback",
                json={"verdict": "down"})

    r = client.get(f"/api/tasks/{n}", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    msgs = {msg["id"]: msg for msg in r.json()["messages"]}
    assert msgs[m]["feedback"] == [
        {"rater": "alex@example.com", "verdict": "down", "mine": True},
    ]


def test_feedback_snapshot_freezes_rated_text(client, app, store):
    _login(client, app)
    n, m = _seed_task_with_message(store, reply="The answer is 42.")
    client.post(f"/api/tasks/{n}/messages/{m}/feedback",
                json={"verdict": "down", "comment": "wrong number"})
    rows = store._base.list_message_feedback() if hasattr(store, "_base") \
        else store.list_message_feedback()
    assert len(rows) == 1
    assert rows[0]["message_snapshot"] == "The answer is 42."
    assert rows[0]["comment"] == "wrong number"
    assert rows[0]["task_number"] == n
    assert rows[0]["channel"] == "web"


@pytest.fixture
def multi_user_on(monkeypatch):
    # The roles below exist only on the multi-user path: Store's boot seed
    # and the login upsert are both gated on VULCAN_MULTI_USER. The test
    # passed wherever that leaked in from a box's env and failed on a clean
    # CI runner; it is requested BEFORE the app so the Store boots with it.
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")


def test_review_feed_scopes_by_role(multi_user_on, client, app, store):
    # The suite conftest pins ECHO_PRIMARY_USER=alex@example.com, and Store's
    # boot seed makes the primary user role='owner' — so alex IS the super
    # admin here, and boss (plain upsert on login) is the member.
    base = store._base if hasattr(store, "_base") else store
    _login(client, app, email="boss@example.com")
    n, m = _seed_task_with_message(store, owner_email="boss@example.com")
    r = client.post(f"/api/tasks/{n}/messages/{m}/feedback",
                    json={"verdict": "up"})
    assert r.status_code == 200, r.text
    # A second rater lands via the store (no second task needed).
    base.set_message_feedback(
        message_id=m, task_number=n, rater="alex@example.com",
        verdict="down", now=int(time.time()),
    )

    # A plain member sees only their own rows.
    r = client.get("/api/feedback")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["is_admin"] is False
    assert {row["rater"] for row in body["feedback"]} == {"boss@example.com"}

    # A super admin sees everyone's.
    _login(client, app, email="alex@example.com")
    r = client.get("/api/feedback")
    body = r.json()
    assert body["is_admin"] is True
    assert {row["rater"] for row in body["feedback"]} == {
        "alex@example.com", "boss@example.com"}


def test_slack_shape_absolute_set_and_guarded_clear(store):
    """The Slack reaction path: toggle=False re-sets idempotently (a dup
    socket+poll delivery must not un-record a vote), and clear_only_verdict
    stops an un-reacted 👍 from erasing a later 👎."""
    base = store._base if hasattr(store, "_base") else store
    now = int(time.time())
    kw = dict(rater="alex@example.com", channel="slack",
              slack_channel="C123", slack_ts="111.222",
              snapshot="neo said a thing", toggle=False)

    assert base.set_message_feedback(verdict="up", now=now, **kw)["verdict"] == "up"
    # Duplicate delivery of the same 👍: still 'up', not cleared.
    assert base.set_message_feedback(verdict="up", now=now, **kw)["verdict"] == "up"
    # A later 👎 replaces it.
    assert base.set_message_feedback(verdict="down", now=now, **kw)["verdict"] == "down"
    # Removing the old 👍 must NOT clear the standing 👎 ...
    base.set_message_feedback(verdict=None, clear_only_verdict="up", now=now, **kw)
    rows = base.list_message_feedback(rater="alex@example.com")
    assert [r["verdict"] for r in rows] == ["down"]
    # ... but removing the 👎 does.
    base.set_message_feedback(verdict=None, clear_only_verdict="down", now=now, **kw)
    assert base.list_message_feedback(rater="alex@example.com") == []
