"""Tests for the per-task chat detail view in the web app.

Covers acceptance criteria from the task-chat detail view ticket:
- /tasks/<n> route renders messages in time order
- voice-origin tasks surface their transcript fragments
- tool calls are collapsed by default (<details> w/o `open`)
- composer POST appends to the canonical web thread + reaches runner
- draft preview cards have a Send button that hits the send path
- destructive-action cards render unconfirmed by default
- pending live tasks include the poll loop
- unauthenticated requests bounce to /login

Each test uses an isolated temp state.db and stubs the lazy-imported
neo.core.runner so no real Claude subprocess fires.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

from neo.core.storage import Store  # noqa: E402


# --- helpers ---------------------------------------------------------------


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
def web_env(monkeypatch, tmp_path):
    db_path = tmp_path / "web-test.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db_path))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "m-id")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "m-secret")
    return db_path


@pytest.fixture
def web_app(web_env):
    import importlib

    import neo.web.app as web_app_mod
    importlib.reload(web_app_mod)
    import neo.web.routes.tasks as tasks_route_mod
    importlib.reload(tasks_route_mod)
    return web_app_mod.create_app()


@pytest.fixture
def client(web_app):
    return TestClient(web_app, base_url="https://testserver")


def _login(client, app, email: str = "alex@example.com"):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _seed_task(db_path: Path, *, task_kind: str = "dm_claude",
               user_message: str = "ping me about the thing") -> int:
    """Mint a task row and return its task_number."""
    store = Store(db_path)
    now = int(time.time())
    n, _ = store.get_or_create_task(
        thread_ts=f"test-thread-{task_kind}-{now}",
        session_uuid=f"sess-{now}",
        conversation_id=f"CAtest_{now}",
        local_task_id=f"L{now}",
        user_message=user_message,
        now=now,
        task_kind=task_kind,
    )
    store.update_task(n, summary=f"chat detail seed #{n}", now=now)
    return n


def _seed_messages(db_path: Path, task_number: int, msgs: list[dict]) -> None:
    store = Store(db_path)
    now = int(time.time())
    for i, m in enumerate(msgs):
        store.append_vulcan_message(
            task_number=task_number,
            author=m.get("author", "alex"),
            source=m.get("source", "vulcan"),
            kind=m.get("kind", "message"),
            body=m.get("body", ""),
            tool_name=m.get("tool_name"),
            tool_args_json=m.get("tool_args_json"),
            tool_output=m.get("tool_output"),
            draft_id=m.get("draft_id"),
            draft_meta_json=m.get("draft_meta_json"),
            action_id=m.get("action_id"),
            now=now + i,
        )


class _StubRunResult:
    def __init__(self, text: str):
        self.final_text = text
        self.session_id = "stub-session"
        self.tool_calls: list[dict] = []
        self.error = None
        self.raw_lines: list[str] = []
        self.was_refreshed = False
        self.mcp_starved = False


class _StubRunner:
    """Drop-in replacement for neo.core.runner — captures run_claude calls
    so the test can assert the composer reached it without spawning a
    real claude subprocess."""

    def __init__(self, reply_text: str = "got it, working on it"):
        self.reply_text = reply_text
        self.calls: list[dict] = []

    def run_claude(self, prompt, workspace, **kwargs):
        self.calls.append({
            "prompt": prompt,
            "workspace": str(workspace),
            **kwargs,
        })
        return _StubRunResult(self.reply_text)

    # The composer now dispatches via runner.run(backend='sdk').
    def run(self, prompt, workspace, **kwargs):
        return self.run_claude(prompt, workspace, **kwargs)


def _install_stub_runner(stub):
    import neo.web.routes.tasks as tasks_mod
    tasks_mod._runner_module = lambda: stub  # type: ignore[assignment]
    # The composer now runs Neo on a background thread; run it inline in
    # tests so the reply is observable without racing. Reset on the per-test
    # module reload in the web_app fixture.
    tasks_mod._COMPOSER_RUN_SYNC = True  # type: ignore[assignment]


def _install_stub_send(send_fn):
    """Stub neo.channels.slack.bot module's send_draft entry point so the draft-card
    Send test can verify dispatch without touching the real send path."""
    import neo.web.routes.tasks as tasks_mod

    class _BotShim:
        send_draft = staticmethod(send_fn)

    tasks_mod._send_module = lambda: _BotShim()  # type: ignore[assignment]


# --- tests -----------------------------------------------------------------


def test_task_detail_redirects_to_login_when_unauthenticated(client, web_env):
    """An unauthenticated GET /tasks/<n> must bounce to /login the same
    way /tasks does. Acceptance criterion: same auth as /tasks."""
    n = _seed_task(web_env)
    r = client.get(f"/tasks/{n}", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/login"


def test_task_detail_renders_messages_in_time_order(
    client, web_app, web_env,
):
    """Messages from multiple sources must render top-to-bottom in
    insertion order. Acceptance criterion #2."""
    n = _seed_task(web_env)
    _seed_messages(web_env, n, [
        {"author": "alex", "source": "vulcan", "body": "MSG-AAA-FIRST"},
        {"author": "echo", "source": "slack", "body": "MSG-BBB-SECOND"},
        {"author": "alex", "source": "triage", "body": "MSG-CCC-THIRD"},
    ])
    _login(client, web_app)

    r = client.get(f"/tasks/{n}")
    assert r.status_code == 200, r.text
    body = r.text
    assert "MSG-AAA-FIRST" in body
    assert "MSG-BBB-SECOND" in body
    assert "MSG-CCC-THIRD" in body
    # Strict time order: AAA before BBB before CCC in the rendered HTML.
    i_aaa = body.index("MSG-AAA-FIRST")
    i_bbb = body.index("MSG-BBB-SECOND")
    i_ccc = body.index("MSG-CCC-THIRD")
    assert i_aaa < i_bbb < i_ccc, (
        "messages must render in time order: got "
        f"AAA@{i_aaa} BBB@{i_bbb} CCC@{i_ccc}"
    )
    # Source chips are present so a multi-surface thread is readable.
    assert "source-chip-slack" in body
    assert "source-chip-triage" in body


def test_task_detail_includes_voice_transcript_when_voice_origin(
    client, web_app, web_env,
):
    """Voice-origin tasks must surface their transcript fragments —
    cross-source continuity #3. We seed source='voice' rows on a
    voice_bg-kind task and assert they render with the voice chip."""
    n = _seed_task(web_env, task_kind="voice_bg",
                   user_message="Acme proposal review")
    _seed_messages(web_env, n, [
        {"author": "alex", "source": "voice",
         "body": "VOICE-ALEX-review the Acme proposal draft"},
        {"author": "echo", "source": "voice",
         "body": "VOICE-ECHO-got it pulling the draft now"},
    ])
    _login(client, web_app)

    r = client.get(f"/tasks/{n}")
    assert r.status_code == 200, r.text
    body = r.text
    assert "VOICE-ALEX-review the Acme proposal draft" in body
    assert "VOICE-ECHO-got it pulling the draft now" in body
    assert "source-chip-voice" in body


def test_task_detail_collapses_tool_calls_by_default(
    client, web_app, web_env,
):
    """Tool calls must render in a collapsed <details> element — they
    expand on user click. Acceptance criterion #2."""
    n = _seed_task(web_env)
    _seed_messages(web_env, n, [
        {"author": "echo", "source": "vulcan", "kind": "tool_call",
         "tool_name": "gcal_list_events",
         "tool_args_json": '{"calendar_id": "primary", "limit": 8}',
         "tool_output": "8 events returned (truncated)"},
    ])
    _login(client, web_app)

    r = client.get(f"/tasks/{n}")
    assert r.status_code == 200, r.text
    body = r.text
    # The tool-call element is present and the wrapper is <details>
    # WITHOUT the `open` attribute so it renders collapsed.
    assert "tool-call" in body
    assert "gcal_list_events" in body
    # The <details> element must NOT carry `open` initially.
    assert "<details class=\"tool-call\" open" not in body, (
        "tool calls must be collapsed by default"
    )
    assert "<details class=\"tool-call\" data-collapsed=\"1\"" in body


def test_task_detail_tool_call_args_redact_secrets(
    client, web_app, web_env,
):
    """Constraint: never render raw token / credential values in expanded
    tool-call output. Redaction is defense-in-depth at render time."""
    n = _seed_task(web_env)
    _seed_messages(web_env, n, [
        {"author": "echo", "source": "vulcan", "kind": "tool_call",
         "tool_name": "drive_search_files",
         "tool_args_json":
             '{"access_token": "sk-LIVE-DO-NOT-RENDER", "query": "RFP"}',
         "tool_output": ""},
    ])
    _login(client, web_app)

    r = client.get(f"/tasks/{n}")
    assert r.status_code == 200, r.text
    body = r.text
    assert "sk-LIVE-DO-NOT-RENDER" not in body, (
        "secrets in tool-call args must be redacted before render"
    )
    assert "[redacted]" in body


def test_task_detail_composer_posts_to_active_surface(
    client, web_app, web_env,
):
    """POST /tasks/<n>/message must append a user row and spawn the
    Claude run via neo.core.runner. Acceptance criterion #4."""
    n = _seed_task(web_env)
    stub = _StubRunner(reply_text="echo-reply-XYZ")
    _install_stub_runner(stub)
    _login(client, web_app)

    r = client.post(
        f"/tasks/{n}/message",
        data={"body": "alex-composer-input-LMNOP"},
    )
    assert r.status_code == 200, r.text
    payload = r.json()
    assert payload["ok"] is True
    assert payload["user_message_id"] > 0
    # echo_message_id is None now — the reply is produced on a background
    # thread (non-blocking composer), not synchronously. We assert the reply
    # actually persisted via the thread rows below.
    assert payload["echo_message_id"] is None

    # Runner was reached with the user's prompt.
    assert len(stub.calls) == 1
    # The composer appends the task's working-notes block after the user's
    # text, so pin the opening rather than the whole string — what matters is
    # that the person's words reach the runner first and unmodified.
    prompt = stub.calls[0]["prompt"]
    assert prompt.startswith("alex-composer-input-LMNOP"), prompt[:200]
    assert "TASK WORKING NOTES" in prompt
    assert stub.calls[0]["task_number"] == n

    # The canonical web thread now has both rows persisted.
    store = Store(web_env)
    msgs = store.list_vulcan_messages(n)
    bodies = [m["body"] for m in msgs]
    assert "alex-composer-input-LMNOP" in bodies
    assert "echo-reply-XYZ" in bodies


def test_task_detail_composer_post_requires_auth(client, web_env):
    """Unauthenticated composer POSTs must NOT append messages. Same
    allowlist gate as /tasks. Acceptance criterion / constraint."""
    n = _seed_task(web_env)
    r = client.post(f"/tasks/{n}/message", data={"body": "anonymous"},
                    follow_redirects=False)
    # Either 302 (HTML caller) or 401 — both indicate "not allowed".
    assert r.status_code in (302, 401)
    # And nothing was appended.
    store = Store(web_env)
    assert store.list_vulcan_messages(n) == []


def test_task_detail_draft_card_send_button_invokes_send_path(
    client, web_app, web_env,
):
    """Acceptance #5: the Send button on a draft preview card POSTs to
    /tasks/<n>/draft/<draft_id>/send which calls the existing send
    path. We stub bot.send_draft to capture the dispatch."""
    n = _seed_task(web_env)
    draft_id = "drft-XYZ-789"
    _seed_messages(web_env, n, [
        {"author": "echo", "source": "slack", "kind": "draft",
         "draft_id": draft_id,
         "draft_meta_json":
             '{"to": "ashby@agency2.example", "subject": "Acme proposal gap review"}',
         "body": "Hi Ashby, here's the gap review..."},
    ])

    captured: dict = {}

    def _fake_send(*, task, draft, sender_email=None):
        captured["task"] = task
        captured["draft"] = draft
        captured["sender_email"] = sender_email

    _install_stub_send(_fake_send)
    _login(client, web_app)
    Store(web_env).upsert_user("alex@example.com")     # a send needs a sender with an account

    # The card renders Send/Edit/Cancel.
    r = client.get(f"/tasks/{n}")
    assert r.status_code == 200, r.text
    body = r.text
    assert f'action="/tasks/{n}/draft/{draft_id}/send"' in body
    assert ">Send</button>" in body
    assert ">Edit</button>" in body
    assert ">Cancel</button>" in body

    # Click Send.
    r2 = client.post(f"/tasks/{n}/draft/{draft_id}/send")
    assert r2.status_code == 200, r2.text
    assert r2.json()["ok"] is True
    assert captured["task"]["task_number"] == n
    assert captured["draft"]["draft_id"] == draft_id
    # The card goes out as whoever clicked, not as the task's owner.
    assert captured["sender_email"] == "alex@example.com"


def test_task_detail_action_confirm_defaults_to_unconfirmed(
    client, web_app, web_env,
):
    """Acceptance #5: destructive-action cards default to NOT-confirmed.
    Only an explicit user click on Confirm flips them. The rendered
    card carries data-confirmed=0 and exposes a Confirm form pointed at
    the confirm endpoint."""
    n = _seed_task(web_env)
    action_id = "act-DEL-FOLDER-42"
    _seed_messages(web_env, n, [
        {"author": "echo", "source": "vulcan", "kind": "action_confirm",
         "action_id": action_id,
         "body": "Delete the 'Acme proposal — drafts' folder permanently?"},
    ])
    _login(client, web_app)

    r = client.get(f"/tasks/{n}")
    assert r.status_code == 200, r.text
    body = r.text
    # Card present and unconfirmed.
    assert f'data-action-id="{action_id}"' in body
    assert 'data-confirmed="0"' in body
    assert "action-confirm-unconfirmed" in body
    assert "action-confirm-confirmed" not in body
    # Confirm form points at the right endpoint.
    assert f'action="/tasks/{n}/action/{action_id}/confirm"' in body

    # Storage reflects unconfirmed state.
    store = Store(web_env)
    rows = [
        m for m in store.list_vulcan_messages(n)
        if m["kind"] == "action_confirm"
    ]
    assert rows and rows[0]["confirmed"] is False

    # Explicit confirm POST flips it.
    r2 = client.post(f"/tasks/{n}/action/{action_id}/confirm")
    assert r2.status_code == 200
    rows2 = [
        m for m in store.list_vulcan_messages(n)
        if m["kind"] == "action_confirm"
    ]
    assert rows2[0]["confirmed"] is True


def test_task_detail_polls_for_updates_when_task_pending(
    client, web_app, web_env,
):
    """Acceptance #6: when status='pending' AND last_active_at is fresh,
    the rendered HTML must carry the poll loop (data-is-live=1) and the
    /since/<id> endpoint must be functional."""
    n = _seed_task(web_env)
    store = Store(web_env)
    # Mark pending + bump last_active_at to "right now" so it's inside
    # the live window.
    now = int(time.time())
    store.update_task(n, status="pending", now=now)
    _seed_messages(web_env, n, [
        {"author": "alex", "source": "vulcan", "body": "first msg"},
    ])
    _login(client, web_app)

    r = client.get(f"/tasks/{n}")
    assert r.status_code == 200, r.text
    body = r.text
    assert 'data-is-live="1"' in body
    # Neo-working indicator visible while in-flight.
    assert " is working…" in body and 'id="echo-working"' in body

    # Polling endpoint returns the strict tail since the rendered last_id.
    # The /since endpoint accepts a JSON Accept header and returns msgs.
    r2 = client.get(f"/tasks/{n}/since/0")
    assert r2.status_code == 200, r2.text
    data = r2.json()
    assert data["is_live"] is True
    assert any("first msg" == m["body"] for m in data["messages"])
    assert data["last_id"] > 0

    # Past the end: empty tail.
    r3 = client.get(f"/tasks/{n}/since/{data['last_id']}")
    assert r3.status_code == 200
    assert r3.json()["messages"] == []


def test_task_detail_not_live_when_task_completed(
    client, web_app, web_env,
):
    """Completed tasks shouldn't drive the 2s poll. data-is-live=0 and
    the "Neo is working..." indicator is absent."""
    n = _seed_task(web_env)
    store = Store(web_env)
    now = int(time.time())
    store.update_task(n, status="completed", now=now, completed_at=now)
    _login(client, web_app)
    r = client.get(f"/tasks/{n}")
    assert r.status_code == 200
    body = r.text
    assert 'data-is-live="0"' in body
    assert 'id="echo-working"' not in body


def test_task_detail_unknown_task_returns_404(client, web_app):
    _login(client, web_app)
    r = client.get("/tasks/9999999")
    assert r.status_code == 404
