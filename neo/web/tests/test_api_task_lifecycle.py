"""The HTTP surface for archive / delete / restore / purge.

The store-level behaviour is pinned in test_task_lifecycle.py. What matters
here is the layer above it: that each route is reachable at the path the app
calls, that a thread in a bin is out of the live list, that ONE person's
tap can never move ANOTHER person's thread, and that the multi-select form
cannot be talked into a cross-tenant purge by sending somebody else's task
numbers in the body.

Hermetic: throwaway SQLite Store + fake OAuth session, matching
test_api_reminders.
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
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "lifecycle-test.db"))
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path / "workspaces"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ALEX},{OTHER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email: str = ALEX):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _task(app, *, n: int, owner: str = ALEX) -> int:
    num, _ = app.state.store.get_or_create_task(
        thread_ts=f"t-{n}", session_uuid=f"s-{n}", conversation_id=f"c-{n}",
        local_task_id=str(n), user_message=f"thread {n}", now=int(time.time()),
        task_kind="dm_claude", owner_email=owner,
    )
    return num


def _numbers(client, view: str | None = None) -> list[int]:
    qs = f"?view={view}" if view else ""
    r = client.get(f"/api/tasks{qs}", headers=JSON)
    assert r.status_code == 200, r.text
    return [t["task_number"] for t in r.json()["tasks"]]


def test_anonymous_is_refused(client, app):
    n = _task(app, n=1)
    assert client.post(f"/api/tasks/{n}/archive", headers=JSON).status_code == 401
    assert client.post(f"/api/tasks/{n}/restore", headers=JSON).status_code == 401
    assert client.post(f"/api/tasks/{n}/purge", headers=JSON).status_code == 401
    assert client.post("/api/tasks/lifecycle", headers=JSON,
                       json={"action": "purge"}).status_code == 401


def test_archive_then_restore_round_trips(client, app):
    _login(client, app)
    live, filed = _task(app, n=1), _task(app, n=2)

    assert client.post(f"/api/tasks/{filed}/archive", headers=JSON).status_code == 200
    assert _numbers(client) == [live]
    assert _numbers(client, "archived") == [filed]
    assert _numbers(client, "deleted") == []

    assert client.post(f"/api/tasks/{filed}/restore", headers=JSON).status_code == 200
    assert sorted(_numbers(client)) == sorted([live, filed])
    assert _numbers(client, "archived") == []


def test_delete_lands_in_the_bin_with_a_countdown(client, app):
    _login(client, app)
    n = _task(app, n=1)
    r = client.delete(f"/api/tasks/{n}", headers=JSON)
    assert r.status_code == 200, r.text
    assert r.json()["purge_after_days"] == 30

    assert _numbers(client) == []
    r = client.get("/api/tasks?view=deleted", headers=JSON)
    body = r.json()
    assert body["purge_after_days"] == 30
    row = body["tasks"][0]
    assert row["task_number"] == n
    assert row["lifecycle"] == "deleted"
    assert row["purge_in_days"] == 30


def test_delete_cancels_the_reminder_that_kept_bringing_it_back(client, app):
    """The whole point. A recurring reminder pointed at a
    thread outlived every delete and re-dispatched into it on a clock."""
    from neo.core import reminders  # noqa: WPS433 — test-local

    _login(client, app)
    n = _task(app, n=1)
    rid = reminders.schedule(
        app.state.store, user_email=ALEX, text="sweep",
        when_local="2099-01-01T09:00:00", repeat="every:30m", task_number=n,
    )["id"]

    assert client.delete(f"/api/tasks/{n}", headers=JSON).status_code == 200
    with app.state.store._conn() as c:
        status = c.execute("SELECT status FROM reminders WHERE id = ?",
                           (rid,)).fetchone()[0]
    assert status == "canceled"


def test_purge_is_final(client, app):
    _login(client, app)
    n = _task(app, n=1)
    client.delete(f"/api/tasks/{n}", headers=JSON)
    assert client.post(f"/api/tasks/{n}/purge", headers=JSON).status_code == 200
    assert app.state.store.get_task(n) is None
    assert _numbers(client, "deleted") == []
    # Gone means gone: the follow-up tap 404s rather than resurrecting it.
    assert client.post(f"/api/tasks/{n}/restore", headers=JSON).status_code == 404


def test_bulk_moves_a_selection(client, app):
    _login(client, app)
    a, b, c = _task(app, n=1), _task(app, n=2), _task(app, n=3)
    r = client.post("/api/tasks/lifecycle", headers=JSON,
                    json={"action": "archive", "task_numbers": [a, b]})
    assert r.status_code == 200, r.text
    assert sorted(r.json()["ok"]) == sorted([a, b])
    assert _numbers(client) == [c]
    assert sorted(_numbers(client, "archived")) == sorted([a, b])


def test_bulk_scope_empties_a_whole_bin(client, app):
    """The "hard delete all" button. The bin is resolved SERVER-side so the
    client never names which threads to destroy."""
    _login(client, app)
    a, b, live = _task(app, n=1), _task(app, n=2), _task(app, n=3)
    client.delete(f"/api/tasks/{a}", headers=JSON)
    client.delete(f"/api/tasks/{b}", headers=JSON)

    r = client.post("/api/tasks/lifecycle", headers=JSON,
                    json={"action": "purge", "scope": "deleted"})
    assert r.status_code == 200, r.text
    assert sorted(r.json()["ok"]) == sorted([a, b])
    assert app.state.store.get_task(a) is None
    assert app.state.store.get_task(b) is None
    assert app.state.store.get_task(live) is not None


def test_bulk_rejects_an_unknown_action(client, app):
    _login(client, app)
    r = client.post("/api/tasks/lifecycle", headers=JSON,
                    json={"action": "obliterate", "task_numbers": [1]})
    assert r.status_code == 400
    assert r.json()["error"] == "bad_action"


def test_the_lifecycle_path_is_not_swallowed_by_the_task_number_route(client, app):
    """`/api/tasks/lifecycle` sits next to `/api/tasks/{task_number}`. If the
    typed path param ever starts matching it, this 400 becomes a 422 and the
    multi-select bar silently stops working."""
    _login(client, app)
    r = client.post("/api/tasks/lifecycle", headers=JSON, json={})
    assert r.status_code == 400


def test_one_person_cannot_move_anothers_thread(client, app):
    _login(client, app, OTHER)
    theirs = _task(app, n=1, owner=ALEX)
    mine = _task(app, n=2, owner=OTHER)

    # 404, not 403: never confirm that another tenant's task number exists.
    for path in (f"/api/tasks/{theirs}/archive", f"/api/tasks/{theirs}/restore",
                 f"/api/tasks/{theirs}/purge"):
        assert client.post(path, headers=JSON).status_code == 404, path
    assert client.delete(f"/api/tasks/{theirs}", headers=JSON).status_code == 404

    t = app.state.store.get_task(theirs)
    assert t is not None and t["archived_at"] == 0 and t["deleted_at"] == 0

    # Their own thread still moves.
    assert client.post(f"/api/tasks/{mine}/archive", headers=JSON).status_code == 200


def test_bulk_cannot_be_handed_someone_elses_task_numbers(client, app):
    _login(client, app, OTHER)
    theirs = _task(app, n=1, owner=ALEX)
    mine = _task(app, n=2, owner=OTHER)

    r = client.post("/api/tasks/lifecycle", headers=JSON,
                    json={"action": "purge", "task_numbers": [mine, theirs]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] == [mine]
    assert body["denied"] == [theirs]
    assert app.state.store.get_task(theirs) is not None
    assert app.state.store.get_task(mine) is None


def test_bulk_scope_only_empties_the_callers_own_bin(client, app):
    _login(client, app, OTHER)
    theirs = _task(app, n=1, owner=ALEX)
    mine = _task(app, n=2, owner=OTHER)
    app.state.store.soft_delete_task(theirs)
    client.delete(f"/api/tasks/{mine}", headers=JSON)

    r = client.post("/api/tasks/lifecycle", headers=JSON,
                    json={"action": "purge", "scope": "deleted"})
    assert r.json()["ok"] == [mine]
    assert app.state.store.get_task(theirs) is not None
