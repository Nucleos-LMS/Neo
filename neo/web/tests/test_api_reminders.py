"""The /api/reminders surface: auth, validation, and per-user scoping.

The engine's own maths is covered in test_reminders.py. What matters here is
that the HTTP layer never lets one person read, create against, or cancel
another person's reminder — reminder ids are sequential, so a guessed id must
404 rather than act.

Hermetic: throwaway SQLite Store + fake OAuth session, matching test_api_push.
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

JSON = {"accept": "application/json"}
ALEX = "alex@example.com"
OTHER = "other@example.com"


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
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "rem-test.db"))
    # Cross-tenant isolation only EXISTS when the multi-user flag is on: with
    # it off, _can_access() returns True for every signed-in user by design
    # (back-compat), so "someone else's thread" is not a concept yet. Pin it
    # rather than inherit it — unpinned, this file passed only on a shell that
    # happened to export VULCAN_MULTI_USER and failed inside the promotion
    # gate's worktree, which exports nothing.
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ALEX},{OTHER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email: str = ALEX):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _create(client, **body):
    payload = {"text": "call the bike shop",
               "when_local": "2099-09-25T11:00:00"}
    payload.update(body)
    return client.post("/api/reminders", headers=JSON, json=payload)


def test_anonymous_is_refused(client):
    assert client.get("/api/reminders", headers=JSON).status_code == 401
    assert _create(client).status_code == 401
    assert client.delete("/api/reminders/1", headers=JSON).status_code == 401


def test_create_then_list(client, app):
    _login(client, app)
    r = _create(client)
    assert r.status_code == 200, r.text
    rem = r.json()["reminder"]
    assert rem["tz"] == "America/Los_Angeles"
    assert "11:00 AM" in rem["when"]

    listed = client.get("/api/reminders", headers=JSON).json()
    assert [x["text"] for x in listed["reminders"]] == ["call the bike shop"]
    assert listed["timezone"] == "America/Los_Angeles"


def test_an_explicit_zone_is_honoured(client, app):
    _login(client, app)
    r = _create(client, tz="Asia/Tokyo")
    assert r.status_code == 200, r.text
    assert r.json()["reminder"]["tz"] == "Asia/Tokyo"


def test_bad_input_explains_itself(client, app):
    """A 400 that just says "bad request" sends the caller guessing."""
    _login(client, app)
    for body, needle in (
        ({"when_local": "2020-01-01T09:00:00"}, "past"),
        ({"tz": "Mars/Olympus"}, "timezone"),
        ({"repeat": "fortnightly"}, "repeat rule"),
        ({"text": "  "}, "something to say"),
    ):
        r = _create(client, **body)
        assert r.status_code == 400, (body, r.text)
        assert needle in r.json()["error"], (body, r.json())


def test_a_reminder_cannot_be_pointed_at_someone_elses_thread(client, app):
    """Otherwise it would post its text into a thread the setter can't read."""
    _login(client, app, OTHER)
    tn = client.post("/api/tasks", headers=JSON,
                     json={"title": "private", "message": "hi"}).json()
    task_number = tn.get("task_number") or tn.get("task", {}).get("task_number")
    assert task_number, tn

    client.cookies.clear()
    _login(client, app, ALEX)
    assert _create(client, task_number=task_number).status_code == 404


def test_reminders_are_scoped_to_their_owner(client, app):
    _login(client, app, ALEX)
    mine = _create(client).json()["reminder"]["id"]

    client.cookies.clear()
    _login(client, app, OTHER)
    _create(client, text="theirs")
    assert [x["text"] for x in
            client.get("/api/reminders", headers=JSON).json()["reminders"]] \
        == ["theirs"]
    # A guessed id belonging to someone else is a 404, not a cancellation.
    assert client.delete(f"/api/reminders/{mine}",
                         headers=JSON).status_code == 404

    client.cookies.clear()
    _login(client, app, ALEX)
    assert client.delete(f"/api/reminders/{mine}",
                         headers=JSON).status_code == 200
    assert client.get("/api/reminders", headers=JSON).json()["reminders"] == []


def test_edit_in_place(client, app):
    """PATCH is the Scheduled tab's flick-to-edit: any subset of fields."""
    _login(client, app)
    rid = _create(client, repeat="monthly").json()["reminder"]["id"]

    r = client.patch(f"/api/reminders/{rid}", headers=JSON,
                     json={"when_local": "2099-01-15T07:30:00",
                           "repeat": "weekly"})
    assert r.status_code == 200, r.text
    rem = r.json()["reminder"]
    assert rem["repeat_rule"] == "weekly"
    assert "7:30 AM" in rem["when"]
    assert rem["schedule"].startswith("Weekly on ")

    # Pause, confirm it still lists (paused), resume.
    assert client.patch(f"/api/reminders/{rid}", headers=JSON,
                        json={"paused": True}).json()["reminder"]["status"] \
        == "paused"
    listed = client.get("/api/reminders", headers=JSON).json()["reminders"]
    assert [x["status"] for x in listed] == ["paused"]
    assert client.patch(f"/api/reminders/{rid}", headers=JSON,
                        json={"paused": False}).json()["reminder"]["status"] \
        == "pending"


def test_edit_bad_input_explains_itself(client, app):
    _login(client, app)
    rid = _create(client).json()["reminder"]["id"]
    r = client.patch(f"/api/reminders/{rid}", headers=JSON,
                     json={"repeat": "fortnightly"})
    assert r.status_code == 400
    assert "repeat rule" in r.json()["error"]


def test_edit_is_owner_scoped(client, app):
    """A guessed id belonging to someone else is a 404, never an edit."""
    _login(client, app, ALEX)
    rid = _create(client).json()["reminder"]["id"]

    client.cookies.clear()
    _login(client, app, OTHER)
    assert client.patch(f"/api/reminders/{rid}", headers=JSON,
                        json={"text": "hijacked"}).status_code == 404
    assert client.patch("/api/reminders/999999", headers=JSON,
                        json={"text": "x"}).status_code == 404
