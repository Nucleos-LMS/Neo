"""The hands-free fast lane (routes/handsfree_intent).

Hermetic: throwaway SQLite Store + fake OAuth session + an injected model.
The property that matters most is SCOPE: whatever the model says, another
owner's task never comes back — including with the multi-user flag OFF,
where the request-scope helper would hand back the unfiltered store.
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

from neo.web.routes import handsfree_intent as hi  # noqa: E402

JSON = {"accept": "application/json"}
OWNER = "owner@example.com"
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


def _make_app(monkeypatch, tmp_path, multi_user: str):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "intent-test.db"))
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path / "workspaces"))
    monkeypatch.setenv("VULCAN_MULTI_USER", multi_user)
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{OWNER},{OTHER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("ECHO_PRIMARY_USER", OWNER)
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture(params=["1", "0"], ids=["multi_user_on", "multi_user_off"])
def app(request, monkeypatch, tmp_path):
    return _make_app(monkeypatch, tmp_path, request.param)


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email: str = OWNER):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _task(app, *, n: int, msg: str, owner: str = OWNER) -> int:
    num, _ = app.state.store.get_or_create_task(
        thread_ts=f"t-{n}", session_uuid=f"s-{n}", conversation_id=f"c-{n}",
        local_task_id=str(n), user_message=msg, now=int(time.time()) + n,
        task_kind="dm_claude", owner_email=owner,
    )
    return num


@pytest.fixture
def model(monkeypatch):
    """The fake fast model. Set `.answer`; read `.prompts`."""
    class M:
        answer: dict | None = None
        prompts: list[str] = []

        def __call__(self, prompt):
            self.prompts.append(prompt)
            return self.answer
    m = M()
    m.prompts = []
    monkeypatch.setattr(hi, "_call", m)
    return m


def _intent(client, text, task=None):
    r = client.post("/api/handsfree/intent", headers=JSON, json={"text": text, "task": task})
    assert r.status_code == 200, r.text
    return r.json()


def test_anonymous_is_refused(client):
    assert client.post("/api/handsfree/intent", json={"text": "x"}).status_code == 401


def test_topic_goto_resolves_to_one_of_mine(client, app, model):
    _login(client, app)
    here = _task(app, n=1, msg="budget review")
    voice = _task(app, n=2, msg="hands-free voice mode on the phone")
    model.answer = {"intent": "goto", "task_numbers": [voice], "confidence": 0.9}
    out = _intent(client, "can you jump over to the task where we were doing the voice mode", here)
    assert out["intent"] == "goto"
    assert out["task"] == voice
    assert "voice mode" in out["title"]
    assert out["candidates"] == [{"task": voice, "title": out["title"]}]
    assert isinstance(out["ms"], int)
    # The recent-task list rode in the prompt so the topic could resolve.
    assert f"{voice}: hands-free voice mode" in model.prompts[0]


def test_another_owners_task_is_never_returned(client, app, model):
    _login(client, app)
    mine = _task(app, n=1, msg="my voice mode notes")
    theirs = _task(app, n=2, msg="voice mode secret plan", owner=OTHER)
    model.answer = {"intent": "goto", "task_numbers": [theirs, mine], "confidence": 0.95}
    out = _intent(client, "go to the voice mode task")
    assert out["intent"] == "goto"
    assert out["task"] == mine
    assert all(c["task"] != theirs for c in out["candidates"])
    # ...and it never reached the prompt either.
    assert "secret plan" not in model.prompts[0]
    # Only theirs named: nothing at all.
    model.answer = {"intent": "goto", "task_numbers": [theirs], "confidence": 0.95}
    assert _intent(client, "go to the secret plan task")["intent"] == "none"


def test_invented_number_and_low_confidence_are_none(client, app, model):
    _login(client, app)
    _task(app, n=1, msg="voice mode")
    model.answer = {"intent": "goto", "task_numbers": [999999], "confidence": 0.99}
    assert _intent(client, "go to task nine nine nine nine nine nine")["intent"] == "none"
    model.answer = {"intent": "goto", "task_numbers": [1], "confidence": 0.3}
    assert _intent(client, "maybe the voice thing")["intent"] == "none"


def test_several_candidates_come_back_as_a_list(client, app, model):
    _login(client, app)
    a = _task(app, n=1, msg="budget review Q4")
    b = _task(app, n=2, msg="budget planning 2027")
    model.answer = {"intent": "goto", "task_numbers": [a, b], "confidence": 0.8}
    out = _intent(client, "go to the budget one")
    assert out["intent"] == "goto"
    assert "task" not in out
    assert [c["task"] for c in out["candidates"]] == [a, b]


def test_back_and_none_and_model_failure(client, app, model):
    _login(client, app)
    model.answer = {"intent": "back", "task_numbers": [], "confidence": 0.9}
    assert _intent(client, "take me back")["intent"] == "back"
    model.answer = {"intent": "none", "task_numbers": [], "confidence": 0.9}
    assert _intent(client, "tell Shiloh task 5 is late")["intent"] == "none"
    model.answer = None  # no key, timeout, junk
    assert _intent(client, "jump to the voice task")["intent"] == "none"


def test_current_task_is_never_the_answer(client, app, model):
    _login(client, app)
    here = _task(app, n=1, msg="voice mode")
    model.answer = {"intent": "goto", "task_numbers": [here], "confidence": 0.9}
    assert _intent(client, "go to the voice mode task", here)["intent"] == "none"


def test_slow_model_degrades_to_none(client, app, monkeypatch):
    _login(client, app)
    _task(app, n=1, msg="voice mode")
    monkeypatch.setattr(hi, "ROUTE_TIMEOUT_SECS", 0.2)

    def slow(prompt):
        time.sleep(1.0)
        return {"intent": "goto", "task_numbers": [1], "confidence": 0.9}
    monkeypatch.setattr(hi, "_call", slow)
    out = _intent(client, "go to the voice mode task")
    assert out["intent"] == "none"
    assert out["ms"] < 900
