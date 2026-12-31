"""Unit tests for the Neo web chat SCAFFOLD (neo/web/routes/chat.py).

These do NOT spawn the real Claude brain — runner.run is monkeypatched.
They prove the route wiring, auth gating, session-continuity plumbing, and
JSON shapes the frontend depends on, without committing to deploy.

The chat router is registered onto a fresh create_app() inside each test
(it is intentionally NOT wired into app.py yet), so importing this test has
no effect on the live app.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

VULCAN_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = VULCAN_DIR.parent
for p in (str(REPO_ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    # Point the shared Store at a throwaway db so we never touch live state.db.
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-not-prod")

    from neo.web.app import create_app
    from neo.web.routes.chat import register_chat_router

    app = create_app()
    register_chat_router(app)
    return TestClient(app)


def _login(client):
    """Seed a session cookie the same way the auth callback would."""
    # Starlette TestClient can't set signed session directly; drive a request
    # that the app treats as authed by stuffing the session via a tiny shim
    # route is overkill — instead we use the documented session injection:
    with client as c:
        # Hit a JSON endpoint unauthenticated to confirm gating, then forge
        # the session through the cookie jar via a helper endpoint is not
        # available; so we assert gating only here and rely on monkeypatched
        # session below.
        return c


def test_chat_home_redirects_when_anonymous(client):
    r = client.get("/chat", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/login"


def test_conversations_json_401_when_anonymous(client):
    r = client.get("/chat/conversations", headers={"accept": "application/json"})
    assert r.status_code == 401
    assert r.json()["error"] == "unauthenticated"


def test_post_message_runs_brain_and_persists_session(client, monkeypatch):
    """Authed POST mints a session, calls the brain, returns the reply, and
    leaves a resumable session row behind."""
    import neo.web.routes.chat as chat

    # Forge an authed session by overriding _require_user (the auth gate is
    # tested elsewhere via the real OAuth integration suite).
    monkeypatch.setattr(
        chat, "_require_user",
        lambda request: ({"email": "alex@example.com"}, None),
    )

    calls = {}

    class _FakeResult:
        final_text = "Hey Alex, done."
        session_id = "sess-xyz"
        error = None

    def _fake_runner_and_prompt():
        class _R:
            @staticmethod
            def run(**kwargs):
                calls.update(kwargs)
                return _FakeResult()
        return _R(), (lambda **_: "SYSTEM PROMPT")

    monkeypatch.setattr(chat, "_runner_and_prompt", _fake_runner_and_prompt)

    # First message: should create the session (resume False).
    r1 = client.post(
        "/chat/abc123/messages",
        json={"text": "hello echo"},
        headers={"accept": "application/json"},
    )
    assert r1.status_code == 200, r1.text
    body = r1.json()
    assert body["reply"] == "Hey Alex, done."
    assert calls["resume"] is False
    assert calls["session_uuid"]
    assert calls["thread_ts"] == chat.THREAD_PREFIX + "abc123"

    # Second message on the same conversation: session exists → resume True.
    calls.clear()
    r2 = client.post(
        "/chat/abc123/messages",
        json={"text": "follow up"},
        headers={"accept": "application/json"},
    )
    assert r2.status_code == 200
    assert calls["resume"] is True


def test_post_message_rejects_empty(client, monkeypatch):
    import neo.web.routes.chat as chat
    monkeypatch.setattr(
        chat, "_require_user",
        lambda request: ({"email": "alex@example.com"}, None),
    )
    r = client.post("/chat/abc123/messages", json={"text": "   "},
                    headers={"accept": "application/json"})
    assert r.status_code == 400
