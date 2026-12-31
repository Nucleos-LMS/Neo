"""Unit tests for the JSON ``/api`` chat layer (neo/web/routes/api.py).

The /api router is the data layer for the React production UI (option B).
It mirrors the existing HTML chat endpoints in routes/tasks.py one-for-one,
in JSON, under /api. These tests prove, for each endpoint:

  * auth-gated → 401 {"error": "unauthenticated"} when logged out
  * correct JSON shape when logged in
  * POST message triggers the shared Claude run via a MOCKED runner
    (no real Claude run)
  * the since-poll returns only rows newer than the cursor
  * draft-send / action-confirm call the right store methods (mocked send)

Hermetic: a throwaway SQLite Store (NEO_STATE_DB → tmp_path), a fake
OAuth client to forge the allowlist session, and a monkeypatched
``neo.core.runner`` so no subprocess / Claude / network ever fires.
"""
from __future__ import annotations

from neo.core.legacy_names import LEGACY_PRIMARY_AUTHOR
import json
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


# ---------------------------------------------------------------------------
# Fake OAuth + login helpers — match the integrations-route tests' shape.
# ---------------------------------------------------------------------------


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
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "api-test.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    return {"db_path": tmp_path / "api-test.db"}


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


def _seed_task(store, *, user_message="Draft the Kai email", kind="dm_claude"):
    now = int(time.time())
    number, _ = store.get_or_create_task(
        thread_ts=f"thr-{now}",
        session_uuid="sess-abc",
        conversation_id="conv-1",
        local_task_id="1",
        user_message=user_message,
        now=now,
        task_kind=kind,
    )
    return number


# ---------------------------------------------------------------------------
# Auth gating — every endpoint 401s when logged out
# ---------------------------------------------------------------------------


def test_all_endpoints_401_when_anonymous(client, store):
    n = _seed_task(store)
    j = {"accept": "application/json"}
    calls = [
        ("get", f"/api/tasks", None),
        ("get", f"/api/tasks/{n}", None),
        ("get", f"/api/tasks/{n}/messages?since=0", None),
        ("post", f"/api/tasks/{n}/messages", {"body": "hi"}),
        ("post", f"/api/tasks/{n}/drafts/d1/send", None),
        ("patch", f"/api/tasks/{n}/drafts/d1", {"subject": "x"}),
        ("post", f"/api/tasks/{n}/actions/a1/confirm", None),
    ]
    for method, path, body in calls:
        fn = getattr(client, method)
        r = fn(path, headers=j, json=body) if body is not None else fn(path, headers=j)
        assert r.status_code == 401, f"{method} {path} -> {r.status_code}"
        assert r.json()["error"] == "unauthenticated"


# ---------------------------------------------------------------------------
# 1. GET /api/tasks
# ---------------------------------------------------------------------------


def test_list_tasks_shape(client, app, store):
    _login(client, app)
    n = _seed_task(store, user_message="Send the recap to Jim")
    r = client.get("/api/tasks", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    tasks = r.json()["tasks"]
    assert any(t["task_number"] == n for t in tasks)
    row = next(t for t in tasks if t["task_number"] == n)
    # exact contract keys
    assert set(row) >= {
        "task_number", "title", "status", "task_kind",
        "last_active_at", "surfaces", "summary",
    }
    assert row["task_kind"] == "dm_claude"
    keys = {s["key"] for s in row["surfaces"]}
    assert keys == {"vulcan", "slack", "teams"}


# ---------------------------------------------------------------------------
# 2. GET /api/tasks/{n}
# ---------------------------------------------------------------------------


def test_task_detail_shape_and_projection(client, app, store):
    _login(client, app)
    n = _seed_task(store)
    now = int(time.time())
    store.append_vulcan_message(
        task_number=n, author=LEGACY_PRIMARY_AUTHOR, source="vulcan", body="hello", now=now,
    )
    store.append_vulcan_message(
        task_number=n, author="echo", source="vulcan",
        kind="tool_call", tool_name="Gmail.create_draft",
        tool_args_json='{"to": "x@y.com", "token": "SEKRET"}',
        tool_output="ok", now=now + 1,
    )
    r = client.get(f"/api/tasks/{n}", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {
        "task", "messages", "last_id", "is_live", "has_more_before",
        "pending_cards",
    }
    assert isinstance(body["pending_cards"], list)
    assert body["task"]["task_number"] == n
    assert set(body["task"]) >= {
        "task_number", "title", "status", "task_kind",
        "last_active_at", "surfaces",
    }
    msgs = body["messages"]
    assert len(msgs) == 2
    assert body["last_id"] == max(m["id"] for m in msgs)
    # _project_message reused: tool_call carries redacted args
    tool = next(m for m in msgs if m["kind"] == "tool_call")
    assert tool["tool_name"] == "Gmail.create_draft"
    assert "[redacted]" in tool["tool_args"]
    assert "SEKRET" not in tool["tool_args"]


def test_task_detail_404_unknown(client, app):
    _login(client, app)
    r = client.get("/api/tasks/999999", headers={"accept": "application/json"})
    assert r.status_code == 404
    assert r.json()["error"] == "not_found"


# ---------------------------------------------------------------------------
# 3. POST /api/tasks/{n}/messages — triggers the run via a mocked runner
# ---------------------------------------------------------------------------


def test_post_message_triggers_run_and_persists(client, app, store, monkeypatch):
    import neo.web.routes.tasks as tasks_mod

    calls = {}

    class _FakeResult:
        final_text = "Done, Alex."
        error = None

    class _FakeRunner:
        @staticmethod
        def run_claude(**kwargs):
            calls.update(kwargs)
            return _FakeResult()

        # The composer now dispatches via runner.run(backend='sdk').
        @staticmethod
        def run(**kwargs):
            calls.update(kwargs)
            return _FakeResult()

    monkeypatch.setattr(tasks_mod, "_runner_module", lambda: _FakeRunner())
    # The composer now runs Neo on a background thread; run it inline here so
    # the assertions below observe the reply + runner call deterministically.
    monkeypatch.setattr(tasks_mod, "_COMPOSER_RUN_SYNC", True)

    _login(client, app)
    n = _seed_task(store)
    r = client.post(
        f"/api/tasks/{n}/messages",
        json={"body": "draft a reply to Jim"},
        headers={"accept": "application/json"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert isinstance(body["message_id"], int)
    assert isinstance(body["last_id"], int)
    # the runner was actually invoked with this task's plumbing. The prompt
    # carries the message plus the appended TASK WORKING NOTES block,
    # so pin the head and the notes marker, not equality.
    assert calls["prompt"].startswith("draft a reply to Jim")
    assert "MAINTAIN THESE NOTES" in calls["prompt"]
    assert calls["task_number"] == n
    # Runs fresh (no --resume): the CLI can't reattach to the bot's SDK-created
    # sessions, so we inject history into the prompt instead of resuming.
    assert calls["session_uuid"] is None
    assert calls["resume"] is False
    # both the user row and Neo's reply landed in the thread. The user row
    # records the SIGNED-IN identity (the author=LEGACY_PRIMARY_AUTHOR hardcode misattributed
    # every user's messages to Alex).
    rows = store.list_vulcan_messages(n, since_id=0)
    authors = [r2["author"] for r2 in rows]
    assert "alex@example.com" in authors and "echo" in authors
    assert any(r2["body"] == "Done, Alex." for r2 in rows)


def test_post_message_empty_body_400(client, app, store):
    _login(client, app)
    n = _seed_task(store)
    r = client.post(
        f"/api/tasks/{n}/messages",
        json={"body": "   "},
        headers={"accept": "application/json"},
    )
    assert r.status_code == 400
    assert r.json()["error"] == "empty_body"


def test_post_message_truncated_multipart_is_upload_incomplete(client, app, store):
    """A multipart POST whose body never finished arriving parses as a form with
    ZERO parts (Starlette reads what it got and does not raise). That is a dead
    upload, not an empty composer — it must say so, because telling someone who
    just attached a screenshot that they "sent nothing" is both wrong and
    unactionable (it happens on a weak mobile connection)."""
    _login(client, app)
    n = _seed_task(store)
    r = client.post(
        f"/api/tasks/{n}/messages",
        content=b"",  # the truncation: declared multipart, no parts delivered
        headers={
            "content-type": "multipart/form-data; boundary=----truncated",
            "accept": "application/json",
        },
    )
    assert r.status_code == 400, r.text
    payload = r.json()
    assert payload["error"] == "upload_incomplete", payload
    # The copy a human reads must name the cause and the fix, not a slug.
    assert "didn't finish uploading" in payload["detail"]
    assert "empty_body" not in r.text


def test_post_message_blank_multipart_body_is_still_empty_body(client, app, store):
    """The narrowness half of the guard: a composer that submitted a PRESENT but
    blank `body` part really did send nothing, and must keep the old
    "empty_body" code. If upload_incomplete swallowed this case too, the new
    message would be a lie in the opposite direction."""
    _login(client, app)
    n = _seed_task(store)
    # Hand-rolled so the request is GENUINELY multipart with exactly one,
    # blank, part. (httpx silently downgrades `data=... , files={}` to
    # urlencoded, which never reaches the multipart branch at all — a version
    # of this test that used it passed against a deliberately broken guard.)
    boundary = "----blankbody"
    raw = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="body"\r\n\r\n'
        f"   \r\n"
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="force_new"\r\n\r\n'
        f"false\r\n"
        f"--{boundary}--\r\n"
    ).encode()
    r = client.post(
        f"/api/tasks/{n}/messages",
        content=raw,
        headers={
            "content-type": f"multipart/form-data; boundary={boundary}",
            "accept": "application/json",
        },
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"] == "empty_body", r.text


def test_post_message_404_unknown_task(client, app):
    _login(client, app)
    r = client.post(
        "/api/tasks/999999/messages",
        json={"body": "hi"},
        headers={"accept": "application/json"},
    )
    assert r.status_code == 404


def test_post_message_with_attachment_saves_file_and_folds_path(
    client, app, store, monkeypatch, tmp_path
):
    """A multipart POST with a file saves it under the task workspace and folds
    the saved path into the stored Alex message (so the worker/brain Read-tools
    it), mirroring the Slack image-attachment convention."""
    import neo.web.routes.tasks as tasks_mod

    class _FakeResult:
        final_text = "Looked at it, Alex."
        error = None

    class _FakeRunner:
        @staticmethod
        def run(**kwargs):
            return _FakeResult()

    monkeypatch.setattr(tasks_mod, "_runner_module", lambda: _FakeRunner())
    monkeypatch.setattr(tasks_mod, "_COMPOSER_RUN_SYNC", True)
    # Keep the workspace inside tmp so the test writes nowhere real.
    monkeypatch.setattr(
        __import__("neo.web.routes.api", fromlist=["_resolve_workspace"]), "_resolve_workspace", lambda task: tmp_path / f"task-{task['task_number']}"
    )

    _login(client, app)
    n = _seed_task(store)
    r = client.post(
        f"/api/tasks/{n}/messages",
        data={"body": "what's in this?", "force_new": "true"},
        files={"files": ("notes.txt", b"hello world", "text/plain")},
        headers={"accept": "application/json"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True

    # File saved under the task workspace attachments dir.
    saved = tmp_path / f"task-{n}" / "attachments" / "notes.txt"
    assert saved.exists() and saved.read_bytes() == b"hello world"

    # The stored user row (signed-in identity) carries both the ask and the
    # Read-tool directive path.
    rows = store.list_vulcan_messages(n, since_id=0)
    alex = next(r2 for r2 in rows if r2["author"] == "alex@example.com")
    assert "what's in this?" in alex["body"]
    assert "Use the Read tool" in alex["body"]
    assert str(saved) in alex["body"]


def test_post_message_attachment_only_no_text_ok(
    client, app, store, monkeypatch, tmp_path
):
    """A message with an attachment but no text is valid (not empty_body)."""
    import neo.web.routes.tasks as tasks_mod

    class _FakeResult:
        final_text = "Got the file."
        error = None

    monkeypatch.setattr(
        tasks_mod, "_runner_module",
        lambda: type("R", (), {"run": staticmethod(lambda **k: _FakeResult())}),
    )
    monkeypatch.setattr(tasks_mod, "_COMPOSER_RUN_SYNC", True)
    monkeypatch.setattr(
        __import__("neo.web.routes.api", fromlist=["_resolve_workspace"]), "_resolve_workspace", lambda task: tmp_path / f"task-{task['task_number']}"
    )

    _login(client, app)
    n = _seed_task(store)
    r = client.post(
        f"/api/tasks/{n}/messages",
        data={"body": "", "force_new": "true"},
        files={"files": ("a.txt", b"data", "text/plain")},
        headers={"accept": "application/json"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True


def test_post_message_file_part_without_body_part_is_not_upload_incomplete(
    client, app, store, monkeypatch, tmp_path
):
    """Files but NO `body` part at all is a COMPLETE upload — the parts that
    matter arrived. Our own composer always sends `body`, but a drag-and-drop
    client or `curl -F files=@x` need not, and calling that a dead connection
    would reject a message we can plainly see. Pins the `and not uploads` half
    of the guard, which nothing else exercises."""
    import neo.web.routes.tasks as tasks_mod

    class _FakeResult:
        final_text = "Got it."
        error = None

    monkeypatch.setattr(
        tasks_mod, "_runner_module",
        lambda: type("R", (), {"run": staticmethod(lambda **k: _FakeResult())}),
    )
    monkeypatch.setattr(tasks_mod, "_COMPOSER_RUN_SYNC", True)
    monkeypatch.setattr(
        __import__("neo.web.routes.api", fromlist=["_resolve_workspace"]),
        "_resolve_workspace", lambda task: tmp_path / f"task-{task['task_number']}",
    )

    _login(client, app)
    n = _seed_task(store)
    r = client.post(
        f"/api/tasks/{n}/messages",
        files={"files": ("shot.png", b"\x89PNG fake", "image/png")},
        headers={"accept": "application/json"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True


# ---------------------------------------------------------------------------
# 3c. Clickable/previewable attachments — serving endpoint + projection
# ---------------------------------------------------------------------------


def test_attachment_endpoint_401_when_anonymous(client, store):
    n = _seed_task(store)
    r = client.get(
        f"/api/tasks/{n}/attachments/anything.png",
        headers={"accept": "application/json"},
    )
    assert r.status_code == 401
    assert r.json()["error"] == "unauthenticated"


def test_attachment_endpoint_404_traversal_and_missing(
    client, app, store, monkeypatch, tmp_path
):
    """A ``..``/absolute name can't escape the attachments dir, and an unknown
    (but well-formed) name 404s rather than leaking the filesystem."""
    import neo.web.routes.api as api_mod

    monkeypatch.setattr(
        api_mod, "_resolve_workspace",
        lambda task: tmp_path / f"task-{task['task_number']}",
    )
    _login(client, app)
    n = _seed_task(store)

    # Traversal attempt (encoded so it reaches the handler as one segment).
    r = client.get(
        f"/api/tasks/{n}/attachments/..%2f..%2fetc%2fpasswd",
        headers={"accept": "application/json"},
    )
    assert r.status_code == 404

    # Well-formed name that doesn't exist on disk.
    r = client.get(
        f"/api/tasks/{n}/attachments/nope.png",
        headers={"accept": "application/json"},
    )
    assert r.status_code == 404


def test_attachment_endpoint_serves_saved_file(
    client, app, store, monkeypatch, tmp_path
):
    import neo.web.routes.api as api_mod

    monkeypatch.setattr(
        api_mod, "_resolve_workspace",
        lambda task: tmp_path / f"task-{task['task_number']}",
    )
    _login(client, app)
    n = _seed_task(store)
    attach_dir = tmp_path / f"task-{n}" / "attachments"
    attach_dir.mkdir(parents=True)
    (attach_dir / "hello.txt").write_bytes(b"hi there")

    # Default = inline.
    r = client.get(f"/api/tasks/{n}/attachments/hello.txt")
    assert r.status_code == 200, r.text
    assert r.content == b"hi there"
    assert "inline" in r.headers["content-disposition"]

    # ?download=1 flips to an attachment disposition.
    r = client.get(f"/api/tasks/{n}/attachments/hello.txt?download=1")
    assert r.status_code == 200
    assert "attachment" in r.headers["content-disposition"]


def test_message_projects_attachments_list(client, app, store, monkeypatch):
    """A Alex message whose body carries the folded attachment block projects an
    ``attachments`` list (basename + task-scoped URL), and the DISPLAYED body is
    just the user's real text with the Read-tool directive stripped."""
    # A legacy author-label row means the instance's primary user; a test DB
    # is a FRESH install with no primary, so name it as the original box does.
    monkeypatch.setenv("ECHO_PRIMARY_USER", "alex@example.com")
    _login(client, app)
    n = _seed_task(store)
    now = int(time.time())
    body = (
        "The user attached 2 files to this message. "
        "Use the Read tool on each path below to see the content:\n"
        f"  - /tmp/neo-workspaces/task-{n}/attachments/shot.png\n"
        f"  - /tmp/neo-workspaces/task-{n}/attachments/notes.txt\n"
        "\nwhat do you make of these?"
    )
    store.append_vulcan_message(
        task_number=n, author=LEGACY_PRIMARY_AUTHOR, source="vulcan", body=body, now=now,
    )
    r = client.get(f"/api/tasks/{n}", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    alex = next(m for m in r.json()["messages"] if m["is_owner"])
    # Displayed body = the real ask only; the directive block is gone.
    assert alex["body"] == "what do you make of these?"
    assert "Use the Read tool" not in alex["body"]
    # Attachments carry basename + task-scoped serving URL.
    names = [a["name"] for a in alex["attachments"]]
    assert names == ["shot.png", "notes.txt"]
    # URL is the plain task-scoped serving path: login-gated, NOT signed —
    # a sig is only minted for a file shared "anyone with the link".
    url0 = alex["attachments"][0]["url"]
    assert url0 == f"/api/tasks/{n}/attachments/shot.png"
    assert alex["attachments"][0]["public"] is False


# ---------------------------------------------------------------------------
# 4. GET /api/tasks/{n}/messages?since=  — returns only newer rows
# ---------------------------------------------------------------------------


def test_since_poll_returns_only_new_rows(client, app, store):
    _login(client, app)
    n = _seed_task(store)
    now = int(time.time())
    id1 = store.append_vulcan_message(
        task_number=n, author=LEGACY_PRIMARY_AUTHOR, source="vulcan", body="one", now=now,
    )
    id2 = store.append_vulcan_message(
        task_number=n, author="echo", source="vulcan", body="two", now=now + 1,
    )
    r = client.get(
        f"/api/tasks/{n}/messages?since={id1}",
        headers={"accept": "application/json"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    ids = [m["id"] for m in body["messages"]]
    assert ids == [id2]
    assert body["last_id"] == id2
    assert "is_live" in body


def test_since_poll_has_no_preview_key_when_flag_off(client, app, store, monkeypatch):
    """F1 stage 3: with ECHO_STREAM_PREVIEW unset (prod today), the poll
    response shape is byte-identical to pre-F1 — no `preview` key, even when
    a row somehow exists."""
    monkeypatch.delenv("ECHO_STREAM_PREVIEW", raising=False)
    _login(client, app)
    n = _seed_task(store)
    now = int(time.time())
    store.set_live_preview(n, "streamed text", started_at=now, now=now)
    r = client.get(f"/api/tasks/{n}/messages?since=0",
                   headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    assert "preview" not in r.json()


def test_since_poll_surfaces_preview_when_flag_on(client, app, store, monkeypatch):
    """Flag on + fresh row on a live task → additive `preview` field carrying
    the scrubbed provisional body; the message tail itself is untouched."""
    monkeypatch.setenv("ECHO_STREAM_PREVIEW", "1")
    _login(client, app)
    n = _seed_task(store)
    now = int(time.time())
    mid = store.append_vulcan_message(
        task_number=n, author=LEGACY_PRIMARY_AUTHOR, source="vulcan", body="hi", now=now,
    )
    store.set_live_preview(n, "provisional streamed reply", started_at=now, now=now)
    r = client.get(f"/api/tasks/{n}/messages?since=0",
                   headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["preview"]["body"] == "provisional streamed reply"
    assert [m["id"] for m in body["messages"]] == [mid]
    assert body["last_id"] == mid  # a preview never advances the poll cursor


def test_since_poll_no_preview_key_when_no_row(client, app, store, monkeypatch):
    monkeypatch.setenv("ECHO_STREAM_PREVIEW", "1")
    _login(client, app)
    n = _seed_task(store)
    r = client.get(f"/api/tasks/{n}/messages?since=0",
                   headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    assert "preview" not in r.json()


# ---------------------------------------------------------------------------
# 5. POST /api/tasks/{n}/drafts/{draft_id}/send
# ---------------------------------------------------------------------------


def test_draft_send_calls_send_path(client, app, store, monkeypatch):
    import neo.web.routes.tasks as tasks_mod

    _login(client, app)
    store.upsert_user("alex@example.com")     # only a known person may send
    n = _seed_task(store)
    now = int(time.time())
    store.append_vulcan_message(
        task_number=n, author="echo", source="vulcan", kind="draft",
        draft_id="d1", draft_meta_json='{"to": "jim@x.com"}', now=now,
    )

    sent = {}

    class _FakeBot:
        @staticmethod
        def send_draft(*, task, draft, sender_email=None):
            sent["task_number"] = task["task_number"]
            sent["draft_id"] = draft["draft_id"]
            sent["sender_email"] = sender_email

    monkeypatch.setattr(tasks_mod, "_send_module", lambda: _FakeBot())

    r = client.post(
        f"/api/tasks/{n}/drafts/d1/send",
        headers={"accept": "application/json"},
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True}
    # A card goes out as WHOEVER TAPPED SEND — here the
    # signed-in user, not an owner read off the task row.
    assert sent == {"task_number": n, "draft_id": "d1",
                    "sender_email": "alex@example.com"}
    # A transparent confirmation row is appended (says what was sent + to whom).
    rows = store.list_vulcan_messages(n, since_id=0)
    assert any(
        "Sent" in (r2["body"] or "") and "jim@x.com" in (r2["body"] or "")
        for r2 in rows
    )


def test_draft_send_404_unknown_draft(client, app, store):
    _login(client, app)
    n = _seed_task(store)
    r = client.post(
        f"/api/tasks/{n}/drafts/nope/send",
        headers={"accept": "application/json"},
    )
    assert r.status_code == 404
    body = r.json()
    assert body["ok"] is False
    assert body["error"] == "draft_not_found"


# ---------------------------------------------------------------------------
# 5b. PATCH /api/tasks/{n}/drafts/{draft_id} — editable artifact (B2)
# ---------------------------------------------------------------------------
#
# The contract the React editable-artifact UI is built against:
#   PATCH {to?, cc?, subject?, body?}  ->  {ok, draft:{draft_id,to,cc,subject,body}}
# In-place: must NOT append a second draft row, and must call the provider's
# UPDATE path (not create). The provider seam is the Slack channel module's
# ``update_draft`` (mocked here so no live Graph/Gmail fires).


def _seed_draft(store, n, *, draft_id="d1", meta=None):
    now = int(time.time())
    import json as _json
    return store.append_vulcan_message(
        task_number=n, author="echo", source="vulcan", kind="draft",
        draft_id=draft_id,
        draft_meta_json=_json.dumps(meta or {
            "to": ["jim@x.com"], "cc": [], "subject": "Recap",
            "body": "Original body", "message_id": "graph-msg-1",
        }),
        body="Original body",
        now=now,
    )


def test_draft_edit_partial_update_changes_only_provided_fields(
    client, app, store, monkeypatch
):
    import neo.web.routes.tasks as tasks_mod

    calls = {}

    class _FakeBot:
        @staticmethod
        def update_draft(*, task, draft, fields):
            calls["task_number"] = task["task_number"]
            calls["draft_id"] = draft["draft_id"]
            calls["fields"] = dict(fields)

    monkeypatch.setattr(tasks_mod, "_send_module", lambda: _FakeBot())

    _login(client, app)
    n = _seed_task(store)
    _seed_draft(store, n)

    r = client.patch(
        f"/api/tasks/{n}/drafts/d1",
        json={"subject": "Updated recap"},
        headers={"accept": "application/json"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    d = body["draft"]
    # only subject changed; everything else preserved (bcc defaults to [])
    assert d == {
        "draft_id": "d1",
        "to": ["jim@x.com"],
        "cc": [],
        "bcc": [],
        "subject": "Updated recap",
        "body": "Original body",
        # body_html: the rich body Send would send; "" = plain.
        "body_html": "",
        # send_as (echo vs user identity) is part of the canonical draft shape
        # now; unset defaults to None.
        "send_as": None,
    }
    # provider got ONLY the provided field (partial PATCH semantics)
    assert calls["fields"] == {"subject": "Updated recap"}
    assert calls["task_number"] == n and calls["draft_id"] == "d1"


def test_draft_edit_is_in_place_no_second_row_and_calls_update_not_create(
    client, app, store, monkeypatch
):
    import neo.web.routes.tasks as tasks_mod

    seen = {"update": 0, "create": 0}

    class _FakeBot:
        @staticmethod
        def update_draft(*, task, draft, fields):
            seen["update"] += 1

        @staticmethod
        def create_draft(*args, **kwargs):  # must NOT be called
            seen["create"] += 1

    monkeypatch.setattr(tasks_mod, "_send_module", lambda: _FakeBot())

    _login(client, app)
    n = _seed_task(store)
    _seed_draft(store, n)

    before = store.list_vulcan_messages(n, since_id=0)
    n_drafts_before = sum(1 for m in before if m["kind"] == "draft")
    draft_row_id = next(m["id"] for m in before if m["kind"] == "draft")

    r = client.patch(
        f"/api/tasks/{n}/drafts/d1",
        json={"to": ["jim@x.com", "finley@example.com"], "body": "New body"},
        headers={"accept": "application/json"},
    )
    assert r.status_code == 200, r.text

    after = store.list_vulcan_messages(n, since_id=0)
    n_drafts_after = sum(1 for m in after if m["kind"] == "draft")
    # IN-PLACE: no new draft row appended
    assert n_drafts_after == n_drafts_before == 1
    # same row id mutated, not a fresh one
    draft_rows = [m for m in after if m["kind"] == "draft"]
    assert draft_rows[0]["id"] == draft_row_id
    # the stored row body + meta reflect the edit
    assert draft_rows[0]["body"] == "New body"
    import json as _json
    meta = _json.loads(draft_rows[0]["draft_meta_json"])
    assert meta["to"] == ["jim@x.com", "finley@example.com"]
    assert meta["body"] == "New body"
    # untouched field preserved
    assert meta["subject"] == "Recap"
    # provider UPDATE path hit exactly once; CREATE never (dupe-draft guard)
    assert seen["update"] == 1
    assert seen["create"] == 0


def test_draft_edit_no_provider_backing_still_updates_stored_row(
    client, app, store, monkeypatch
):
    """A web-only draft card (bot module lacks update_draft) edits the
    stored row without erroring — there is nothing to PATCH upstream."""
    import neo.web.routes.tasks as tasks_mod

    class _BareBot:
        pass  # no update_draft attribute

    monkeypatch.setattr(tasks_mod, "_send_module", lambda: _BareBot())

    _login(client, app)
    n = _seed_task(store)
    _seed_draft(store, n)

    r = client.patch(
        f"/api/tasks/{n}/drafts/d1",
        json={"subject": "Local only"},
        headers={"accept": "application/json"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["draft"]["subject"] == "Local only"


def test_draft_edit_404_unknown_draft(client, app, store):
    _login(client, app)
    n = _seed_task(store)
    r = client.patch(
        f"/api/tasks/{n}/drafts/nope",
        json={"subject": "x"},
        headers={"accept": "application/json"},
    )
    assert r.status_code == 404
    body = r.json()
    assert body["ok"] is False
    assert body["error"] == "draft_not_found"


def test_draft_edit_404_unknown_task(client, app):
    _login(client, app)
    r = client.patch(
        "/api/tasks/999999/drafts/d1",
        json={"subject": "x"},
        headers={"accept": "application/json"},
    )
    assert r.status_code == 404


def test_draft_edit_provider_failure_does_not_mutate_stored_row(
    client, app, store, monkeypatch
):
    """If the provider PATCH raises, return 502 and leave the stored draft
    untouched (no silent drift between the web app and the provider draft)."""
    import neo.web.routes.tasks as tasks_mod

    class _BoomBot:
        @staticmethod
        def update_draft(*, task, draft, fields):
            raise RuntimeError("graph 500")

    monkeypatch.setattr(tasks_mod, "_send_module", lambda: _BoomBot())

    _login(client, app)
    n = _seed_task(store)
    _seed_draft(store, n)

    r = client.patch(
        f"/api/tasks/{n}/drafts/d1",
        json={"subject": "Should not persist"},
        headers={"accept": "application/json"},
    )
    assert r.status_code == 502
    body = r.json()
    assert body["ok"] is False
    assert body["error"] == "update_failed"
    # stored row unchanged
    import json as _json
    draft = store.get_vulcan_draft(n, "d1")
    meta = _json.loads(draft["draft_meta_json"])
    assert meta["subject"] == "Recap"


# ---------------------------------------------------------------------------
# 6. POST /api/tasks/{n}/actions/{action_id}/confirm
# ---------------------------------------------------------------------------


def test_action_confirm_flips_row(client, app, store):
    _login(client, app)
    n = _seed_task(store)
    now = int(time.time())
    store.append_vulcan_message(
        task_number=n, author="echo", source="vulcan",
        kind="action_confirm", action_id="a1", now=now,
    )
    r = client.post(
        f"/api/tasks/{n}/actions/a1/confirm",
        headers={"accept": "application/json"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    # the store row is now confirmed
    rows = store.list_vulcan_messages(n, since_id=0)
    act = next(r2 for r2 in rows if r2["action_id"] == "a1")
    assert act["confirmed"] is True


def test_action_dismiss_survives_reload(client, app, store):
    """Dismissing a confirm card must persist AND project back to the client:
    the dismiss endpoint stamps draft_meta_json.dismissed, and the task-detail
    projection must carry it or the card re-renders as unanswered on every
    reload."""
    _login(client, app)
    n = _seed_task(store)
    now = int(time.time())
    store.append_vulcan_message(
        task_number=n, author="echo", source="vulcan",
        kind="action_confirm", action_id="a2", now=now,
    )
    r = client.post(
        f"/api/tasks/{n}/actions/a2/dismiss",
        headers={"accept": "application/json"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["dismissed"] is True
    # a fresh task-detail load projects the dismissed flag
    r = client.get(f"/api/tasks/{n}", headers={"accept": "application/json"})
    assert r.status_code == 200
    msg = next(m for m in r.json()["messages"]
               if m.get("kind") == "action_confirm" and m.get("action_id") == "a2")
    assert msg["draft_meta"]["dismissed"] is True
    assert msg["confirmed"] is False


def test_action_confirm_survives_reload(client, app, store):
    """Same reload guarantee for the confirm side: the projected row carries
    confirmed=True after the tap."""
    _login(client, app)
    n = _seed_task(store)
    now = int(time.time())
    store.append_vulcan_message(
        task_number=n, author="echo", source="vulcan",
        kind="action_confirm", action_id="a3", now=now,
    )
    r = client.post(
        f"/api/tasks/{n}/actions/a3/confirm",
        headers={"accept": "application/json"},
    )
    assert r.status_code == 200, r.text
    r = client.get(f"/api/tasks/{n}", headers={"accept": "application/json"})
    assert r.status_code == 200
    msg = next(m for m in r.json()["messages"]
               if m.get("kind") == "action_confirm" and m.get("action_id") == "a3")
    assert msg["confirmed"] is True


def test_action_confirm_404_unknown(client, app, store):
    _login(client, app)
    n = _seed_task(store)
    r = client.post(
        f"/api/tasks/{n}/actions/nope/confirm",
        headers={"accept": "application/json"},
    )
    assert r.status_code == 404
    body = r.json()
    assert body["ok"] is False
    assert body["error"] == "action_not_found"


# ---------------------------------------------------------------------------
# 6. GET /api/contacts — federated people typeahead
# ---------------------------------------------------------------------------
#
# Fans a query out to the enabled contacts sources (per contacts_apps), merges
# + dedupes + ranks, caps at 8. MUST NOT 500 when a source raises/is absent.


def test_contacts_short_query_returns_empty_without_fanout(client, app, store, monkeypatch):
    import neo.web.routes.api as api_mod

    called = {"n": 0}

    def _boom(q, email):
        called["n"] += 1
        raise AssertionError("source must not be called for short q")

    monkeypatch.setitem(api_mod._CONTACT_SOURCES, "ms_graph", _boom)

    _login(client, app)
    r = client.get("/api/contacts?q=a", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    assert r.json() == {"contacts": []}
    assert called["n"] == 0


def test_contacts_source_raising_is_skipped_no_500(client, app, store, monkeypatch):
    import neo.web.routes.api as api_mod

    def _raises(q, email):
        raise RuntimeError("wrapper is broken")

    def _ok(q, email):
        return [{"name": "Jane Roe", "email": "jane@acme.com", "source": "slack"}]

    # ms_graph blows up; slack succeeds — endpoint degrades, never 500s.
    monkeypatch.setitem(api_mod._CONTACT_SOURCES, "ms_graph", _raises)
    monkeypatch.setitem(api_mod._CONTACT_SOURCES, "slack", _ok)

    _login(client, app)
    r = client.get("/api/contacts?q=jane", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    contacts = r.json()["contacts"]
    assert {"name": "Jane Roe", "email": "jane@acme.com", "source": "slack"} in contacts


def test_contacts_dedupes_by_lowercased_email_keeps_first(client, app, store, monkeypatch):
    import neo.web.routes.api as api_mod

    def _graph(q, email):
        return [{"name": "Jane Roe", "email": "Jane@Acme.com", "source": "ms_graph"}]

    def _slack(q, email):
        # same address, different case + source — must be dropped (first wins)
        return [{"name": "J. Roe", "email": "jane@acme.com", "source": "slack"}]

    monkeypatch.setitem(api_mod._CONTACT_SOURCES, "ms_graph", _graph)
    monkeypatch.setitem(api_mod._CONTACT_SOURCES, "slack", _slack)

    _login(client, app)
    r = client.get("/api/contacts?q=jane", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    contacts = r.json()["contacts"]
    addrs = [c["email"] for c in contacts]
    assert addrs.count("jane@acme.com") == 1
    kept = next(c for c in contacts if c["email"] == "jane@acme.com")
    # first source (ms_graph, iteration order) wins; email lowercased
    assert kept["source"] == "ms_graph"
    assert kept["name"] == "Jane Roe"


def test_contacts_disabled_slug_is_not_called(client, app, store, monkeypatch):
    import neo.web.routes.api as api_mod

    called = {"slack": 0, "ms_graph": 0}

    def _slack(q, email):
        called["slack"] += 1
        return [{"name": "x", "email": "x@x.com", "source": "slack"}]

    def _graph(q, email):
        called["ms_graph"] += 1
        return [{"name": "g", "email": "g@g.example", "source": "ms_graph"}]

    monkeypatch.setitem(api_mod._CONTACT_SOURCES, "slack", _slack)
    monkeypatch.setitem(api_mod._CONTACT_SOURCES, "ms_graph", _graph)

    _login(client, app)
    # Restrict enabled sources to slack only.
    base = store._base if hasattr(store, "_base") else store
    base.set_user_settings("alex@example.com", {"contacts_apps": ["slack"]}, now=int(time.time()))

    r = client.get("/api/contacts?q=hello", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    assert called["slack"] == 1
    assert called["ms_graph"] == 0


def test_contacts_401_when_anonymous(client, store):
    r = client.get("/api/contacts?q=jane", headers={"accept": "application/json"})
    assert r.status_code == 401
    assert r.json()["error"] == "unauthenticated"


def test_settings_exposes_contacts_app_options(client, app, store):
    _login(client, app)
    r = client.get("/api/settings", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    body = r.json()
    # Two credential-free/always-on sources were added ahead of
    # the connection-gated ones — the local org directory (registered users,
    # aliases, prior participants) and the Google Workspace directory (rides
    # the existing google_admin grant).
    # google_personal — the PER-USER Google row — joins the list,
    # so someone whose only Google is their own account has a toggle at all.
    # It reads the same People API as google_primary;
    # _federate_contacts dedupes by address, so both being on is harmless.
    assert body["contacts_app_options"] == [
        "org", "google_directory", "ms_graph", "slack",
        "google_primary", "google_personal", "hubspot",
    ]
    assert body["settings"]["contacts_apps"] == ["ms_graph", "slack", "hubspot", "google_primary"]


# ---------------------------------------------------------------------------
# 7. PATCH draft — bcc now round-trips (feature-required editable field)
# ---------------------------------------------------------------------------


def test_draft_edit_bcc_round_trips(client, app, store, monkeypatch):
    import neo.web.routes.tasks as tasks_mod

    class _FakeBot:
        @staticmethod
        def update_draft(*, task, draft, fields):
            pass

    monkeypatch.setattr(tasks_mod, "_send_module", lambda: _FakeBot())

    _login(client, app)
    n = _seed_task(store)
    _seed_draft(store, n)

    r = client.patch(
        f"/api/tasks/{n}/drafts/d1",
        json={"bcc": ["secret@x.com"]},
        headers={"accept": "application/json"},
    )
    assert r.status_code == 200, r.text
    d = r.json()["draft"]
    # bcc appears in the response projection and reflects the edit
    assert d["bcc"] == ["secret@x.com"]
    # persisted in the stored meta
    import json as _json
    rows = store.list_vulcan_messages(n, since_id=0)
    draft_row = next(m for m in rows if m["kind"] == "draft")
    meta = _json.loads(draft_row["draft_meta_json"])
    assert meta["bcc"] == ["secret@x.com"]


# ---------------------------------------------------------------------------
# Viewer-aware author projection (the misattribution fix)
# ---------------------------------------------------------------------------


def test_project_message_viewer_aware_authors():
    """A message renders as "yours" (is_owner) ONLY for the person who wrote it;
    everyone else sees a labeled participant bubble. Legacy author-label rows mean
    the primary user. Neo rows are neither."""
    from neo.web.routes.tasks import _project_message

    jordan_row = {
        "id": 1, "author": "grayson.example@example.com", "source": "vulcan",
        "kind": "message", "body": "build it", "created_at": 1,
    }
    # Gray viewing his own message → his own bubble.
    out = _project_message(dict(jordan_row), viewer_email="grayson.example@example.com")
    assert out["is_owner"] is True and out["is_participant"] is False
    # Alex viewing Gray's message → labeled participant, NOT Alex's own.
    out = _project_message(dict(jordan_row), viewer_email="alex@example.com")
    assert out["is_owner"] is False and out["is_participant"] is True
    assert out["author_name"] == "grayson.example@example.com"

    legacy_row = {
        "id": 2, "author": LEGACY_PRIMARY_AUTHOR, "source": "vulcan",
        "kind": "message", "body": "hi", "created_at": 2,
    }
    # Legacy author-label rows resolve to the primary user.
    out = _project_message(dict(legacy_row), viewer_email="alex@example.com")
    assert out["is_owner"] is True
    out = _project_message(dict(legacy_row), viewer_email="person13@example.com")
    assert out["is_owner"] is False and out["is_participant"] is True
    # No viewer context (legacy/internal callers) keeps the old literal meaning.
    out = _project_message(dict(legacy_row))
    assert out["is_owner"] is True

    echo_row = {
        "id": 3, "author": "echo", "source": "vulcan",
        "kind": "message", "body": "done", "created_at": 3,
    }
    out = _project_message(dict(echo_row), viewer_email="alex@example.com")
    assert out["is_owner"] is False and out["is_participant"] is False


def test_guest_cannot_create_task(client, app, store):
    """Guests (external collaborators) can open shared threads but never start
    new conversations against the org's Neo."""
    base = store._base if hasattr(store, "_base") else store
    base.add_invited_user("member_f@vendor.example", role="member")  # forced → guest
    _login(client, app, email="member_f@vendor.example")
    r = client.post("/api/tasks", headers={"accept": "application/json"})
    assert r.status_code == 403
    assert r.json()["error"] == "guest_cannot_create"
    # …while an org member can (control).
    _login(client, app, email="alex@example.com")
    r = client.post("/api/tasks", headers={"accept": "application/json"})
    assert r.status_code == 200 and r.json()["task_number"]


def test_share_provisions_the_recipient(client, app, store):
    """Adding someone to a thread GIVES THEM A WAY IN.

    A share that only writes a task_shares row leaves the recipient with no
    account, so the login gate refuses them.

    So the share provisions the account itself, so there is nothing left to
    repair and ``can_invite_to_org`` is False on every path. What still
    matters is the ROLE they land with: external -> guest (shared threads
    only), org domain -> member. That rule lives in add_invited_user and is
    what keeps externals from being minted as full members.
    """
    base = store._base if hasattr(store, "_base") else store
    base.add_org_domain("example.com", added_by="test")
    _login(client, app)
    # Hermetic env has no auto-provisioned users row — create the sharer as
    # admin+ explicitly (example.com is an org domain here, so no forcing).
    base.add_invited_user("alex@example.com", role="admin")
    n = _seed_task(store)

    r = client.post(f"/api/tasks/{n}/participants",
                    json={"email": "outsider@partner.example"},
                    headers={"accept": "application/json"})
    assert r.status_code == 200
    body = r.json()
    assert body["recipient_in_org"] is True       # provisioned by the share
    assert body["can_invite_to_org"] is False     # nothing left to repair
    assert body["suggested_role"] == "guest"
    # An external lands as a GUEST, and that row is what the login gate reads.
    assert base.get_user("outsider@partner.example")["role"] == "guest"
    assert base.email_allowed_by_db("outsider@partner.example") is True

    # Org-domain address → a full member.
    r = client.post(f"/api/tasks/{n}/participants",
                    json={"email": "teammate@example.com"},
                    headers={"accept": "application/json"})
    assert r.json()["suggested_role"] == "member"
    assert base.get_user("teammate@example.com")["role"] == "member"

    # Already in the org → untouched, never demoted by a later share.
    base.add_invited_user("known@example.com", role="admin")
    r = client.post(f"/api/tasks/{n}/participants",
                    json={"email": "known@example.com"},
                    headers={"accept": "application/json"})
    body = r.json()
    assert body["recipient_in_org"] is True
    assert body["can_invite_to_org"] is False
    assert base.get_user("known@example.com")["role"] == "admin"


def test_draft_card_reads_differently_to_each_viewer(client, app, store):
    """The same card tells each person in a shared thread what THEY can do
    with it.

    The owner is never in someone else's send_as_options -- the "nobody else
    can send as the owner" rule, stated on the card instead of discovered by
    tapping a button that 403s.
    """
    base = store._base if hasattr(store, "_base") else store
    base.add_org_domain("example.com", added_by="test")
    n = _seed_task(store)                       # owned by alex@example.com
    now = int(time.time())
    store.append_vulcan_message(
        task_number=n, author="echo", source="vulcan", kind="draft",
        draft_id="dv", now=now,
        draft_meta_json=('{"type": "email", "to": "jim@x.com", '
                         '"subject": "Hi", '
                         '"_sender_email": "alex@example.com"}'),
    )

    def _card_for(email):
        _login(client, app, email=email)
        r = client.get(f"/api/tasks/{n}", headers={"accept": "application/json"})
        assert r.status_code == 200, r.text
        row = next(m for m in r.json()["messages"] if m.get("draft_id") == "dv")
        return row.get("viewer") or {}

    # The person it was written for: no mismatch, sends as themselves.
    mine = _card_for("alex@example.com")
    assert mine["sends_from"] == "alex@example.com"
    assert mine["voice_mismatch"] is False

    # A teammate on the thread: same card, different reading.
    base.add_invited_user("finley@example.com", role="member")
    base.share_task(n, "finley@example.com", via="manual")
    hers = _card_for("finley@example.com")
    assert hers["sends_from"] == "finley@example.com"
    assert hers["authored_for"] == "alex@example.com"
    assert hers["voice_mismatch"] is True
    # THE rule: the owner is not an option for her, whatever else is.
    assert "alex@example.com" not in hers["send_as_options"]
    assert set(hers["send_as_options"]) <= {"user", "echo"}

    # A guest: read-only, and no speaking as Neo either.
    base.add_invited_user("member_f@vendor.example", role="member")   # forced -> guest
    base.share_task(n, "member_f@vendor.example", via="manual")
    theirs = _card_for("member_f@vendor.example")
    assert theirs["can_send"] is False
    assert theirs["send_as_options"] == []


def test_a_teammates_card_is_not_the_owner_in_their_name(client, app, store, monkeypatch):
    """A body written for Alex says "I spoke with Drew last week". Rendered for
    Finley with her signature, that is Finley claiming his actions -- a
    false first-person claim in outbound mail, one tap from sending.

    So her card does not carry his body. The rewrite is a model call, so what
    she gets instantly is the attributed relay, which claims nothing, and the
    button says so until the rewrite lands.

    She holds her OWN mailbox here, which is what makes the rewrite the
    destination: a viewer whose only option is "as Neo" is ALREADY in a
    different voice and keeps the relay as the finished body (that path is
    covered by the echo-only case below).
    """
    import sys as _sys
    from pathlib import Path as _Path
    _vdir = str(_Path(__file__).resolve().parents[1])
    if _vdir not in _sys.path:
        _sys.path.insert(0, _vdir)
    import neo.web.routes.tasks as tasks_mod
    from neo.web import draft_voice as dv
    base = store._base if hasattr(store, "_base") else store
    base.add_org_domain("example.com", added_by="test")
    monkeypatch.setattr(tasks_mod, "_viewer_holds_connection", lambda v, s: True)
    monkeypatch.setattr(dv, "_start_revoice", lambda *a, **k: None)
    n = _seed_task(store)                       # owned by alex@example.com
    body = "Hi Jim,\n\nI spoke with Drew last week and he is on board.\n\nAlex"
    store.append_vulcan_message(
        task_number=n, author="echo", source="vulcan", kind="draft",
        draft_id="dvoice", now=int(time.time()),
        draft_meta_json=json.dumps({
            "type": "email", "to": "jim@x.com", "subject": "SOW",
            "body": body, "_sender_email": "alex@example.com",
        }),
    )
    base.add_invited_user("finley@example.com", role="member")
    base.share_task(n, "finley@example.com", via="manual")

    def _card(email):
        _login(client, app, email=email)
        r = client.get(f"/api/tasks/{n}", headers={"accept": "application/json"})
        assert r.status_code == 200, r.text
        return next(m for m in r.json()["messages"] if m.get("draft_id") == "dvoice")

    mine = _card("alex@example.com")
    assert mine["draft_meta"]["body"] == body       # his own card is untouched

    hers = _card("finley@example.com")
    assert hers["draft_meta"]["body"] != body
    # Attributed to the author by name (the fixture's display name), so
    # nothing in it is a claim of hers.
    assert "asked me to pass this along" in hers["draft_meta"]["body"]
    assert hers["viewer"]["voice"] == "relay"
    assert hers["viewer"]["send_label"] == "Send as written"
    # The thread row itself is still the one shared proposal: his card after
    # hers is byte-identical to his card before it.
    assert _card("alex@example.com")["draft_meta"]["body"] == body


def test_echo_only_viewer_keeps_the_relay_as_the_finished_body(client, app, store, monkeypatch):
    """A viewer with no mailbox of their own can only send AS ECHO, and the
    relay already IS that voice -- "Alex asked me to pass this along" is
    literally what echo@ would be doing.

    Rewriting into her first person and then posting it from echo@ would make
    the mail claim to be from someone it is not, so that viewer gets no pending
    rewrite and no hedged button: the relay is finished text.
    """
    import sys as _sys
    from pathlib import Path as _Path
    _vdir = str(_Path(__file__).resolve().parents[1])
    if _vdir not in _sys.path:
        _sys.path.insert(0, _vdir)
    import neo.web.routes.tasks as tasks_mod
    base = store._base if hasattr(store, "_base") else store
    base.add_org_domain("example.com", added_by="test")
    monkeypatch.setattr(tasks_mod, "_viewer_holds_connection", lambda v, s: False)
    n = _seed_task(store)                       # owned by alex@example.com
    body = "Hi Jim,\n\nI spoke with Drew last week and he is on board.\n\nAlex"
    store.append_vulcan_message(
        task_number=n, author="echo", source="vulcan", kind="draft",
        draft_id="decho", now=int(time.time()),
        draft_meta_json=json.dumps({
            "type": "email", "to": "jim@x.com", "subject": "SOW",
            "body": body, "_sender_email": "alex@example.com",
        }),
    )
    base.add_invited_user("finley@example.com", role="member")
    base.share_task(n, "finley@example.com", via="manual")

    _login(client, app, email="finley@example.com")
    r = client.get(f"/api/tasks/{n}", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    card = next(m for m in r.json()["messages"] if m.get("draft_id") == "decho")
    assert card["viewer"]["send_as_options"] == ["echo"]
    assert "asked me to pass this along" in card["draft_meta"]["body"]
    assert card["viewer"]["voice"] == "relay"
    # Not "Send as written": nothing is pending behind this one.
    assert card["viewer"]["send_label"] == "Send"


def test_what_the_viewer_read_is_what_gets_sent(client, app, store, monkeypatch):
    """The per-viewer body would be theatre if the send transmitted the shared
    proposal anyway -- the text would swap under a finger already on Send."""
    from neo.domain import draft_send
    base = store._base if hasattr(store, "_base") else store
    base.put_draft_materialization(
        4242, "dm1", "finley@example.com", body="Alex asked me to pass this along.",
        voice="relay", source_hash=base.draft_body_hash("I spoke with Drew."),
    )
    monkeypatch.setenv("NEO_STATE_DB", str(base.db_path))
    sent = {}
    monkeypatch.setattr(draft_send, "assert_can_send", lambda *a, **k: None)
    monkeypatch.setattr(draft_send, "_send_email_reply", lambda m: sent.update(m))
    draft_send.send_draft(
        task={"task_number": 4242, "owner_email": "alex@example.com"},
        draft={"draft_id": "dm1", "draft_meta_json": json.dumps(
            {"type": "email", "to": "jim@x.com", "body": "I spoke with Drew."})},
        sender_email="finley@example.com",
    )
    assert sent["body"] == "Alex asked me to pass this along."
    assert sent["_sender_email"] == "finley@example.com"


def test_draft_sends_as_the_person_who_clicked(client, app, store, monkeypatch):
    """A card goes out as WHOEVER TAPS SEND, never as the thread's owner.

    _sender_email used to be read off task.owner_email, so a teammate's tap on
    a card in Alex's thread transmitted from alex@example.com on Alex's delegated
    token. The choke point under it (_delegated_token_path) only ever accepts
    the sender's OWN credential, so handing it the clicker is the whole fix.
    """
    import neo.web.routes.tasks as tasks_mod
    base = store._base if hasattr(store, "_base") else store
    base.add_org_domain("example.com", added_by="test")
    n = _seed_task(store)                      # owned by alex@example.com
    base.add_invited_user("finley@example.com", role="member")
    base.share_task(n, "finley@example.com", via="manual")
    now = int(time.time())
    store.append_vulcan_message(
        task_number=n, author="echo", source="vulcan", kind="draft",
        draft_id="d9", draft_meta_json='{"to": "jim@x.com"}', now=now,
    )

    seen = {}

    class _FakeBot:
        @staticmethod
        def send_draft(*, task, draft, sender_email=None):
            seen["sender_email"] = sender_email

    monkeypatch.setattr(tasks_mod, "_send_module", lambda: _FakeBot())

    _login(client, app, email="finley@example.com")
    r = client.post(f"/api/tasks/{n}/drafts/d9/send",
                    headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    assert seen["sender_email"] == "finley@example.com"
    assert seen["sender_email"] != (base.get_task(n).get("owner_email"))


def test_guest_cannot_send_a_draft(client, app, store, monkeypatch):
    """Tapping Send TRANSMITS — real mail, a Slack DM, a live social post.
    Thread participation doesn't buy that."""
    # The guest gate only exists when multi-user is on: _scope() is None with
    # the flag off and the gate opens by design. Pin it rather than inherit it
    # — unpinned, this test passed only on a shell that happened to export
    # VULCAN_MULTI_USER and failed inside the promotion gate's worktree, which
    # exports nothing (same trap as test_api_reminders).
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    import neo.web.routes.tasks as tasks_mod
    base = store._base if hasattr(store, "_base") else store
    base.add_org_domain("example.com", added_by="test")
    n = _seed_task(store)
    base.add_invited_user("member_f@vendor.example", role="member")  # forced -> guest
    base.share_task(n, "member_f@vendor.example", via="manual")
    now = int(time.time())
    store.append_vulcan_message(
        task_number=n, author="echo", source="vulcan", kind="draft",
        draft_id="d8", draft_meta_json='{"to": "jim@x.com"}', now=now,
    )

    fired = []

    class _FakeBot:
        @staticmethod
        def send_draft(*, task, draft, sender_email=None):
            fired.append(sender_email)

    monkeypatch.setattr(tasks_mod, "_send_module", lambda: _FakeBot())

    _login(client, app, email="member_f@vendor.example")
    r = client.post(f"/api/tasks/{n}/drafts/d8/send",
                    headers={"accept": "application/json"})
    assert r.status_code == 403
    assert r.json()["error"] == "guest_cannot_send"
    assert fired == []            # nothing was transmitted

    # Control: an org member on the same thread can.
    base.add_invited_user("finley@example.com", role="member")
    base.share_task(n, "finley@example.com", via="manual")
    _login(client, app, email="finley@example.com")
    r = client.post(f"/api/tasks/{n}/drafts/d8/send",
                    headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    assert fired == ["finley@example.com"]


def test_guest_cannot_add_or_remove_participants(client, app, store, monkeypatch):
    """A guest takes part in a shared thread; they do not decide who else is
    on it. Participation used to be the only gate, so a
    guest could pull anyone into a thread they were merely a guest on."""
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")  # see test_guest_cannot_send_a_draft
    base = store._base if hasattr(store, "_base") else store
    base.add_org_domain("example.com", added_by="test")
    n = _seed_task(store)
    base.add_invited_user("member_f@vendor.example", role="member")  # forced -> guest
    base.share_task(n, "member_f@vendor.example", via="manual")
    _login(client, app, email="member_f@vendor.example")

    # The guest can reach the thread...
    assert client.get(f"/api/tasks/{n}",
                      headers={"accept": "application/json"}).status_code == 200

    # ...but not grow it.
    r = client.post(f"/api/tasks/{n}/participants",
                    json={"email": "stranger@elsewhere.example"},
                    headers={"accept": "application/json"})
    assert r.status_code == 403
    assert r.json()["error"] == "guest_cannot_manage_participants"
    assert base.get_user("stranger@elsewhere.example") is None   # no account minted
    assert base.task_shared_with(n, "stranger@elsewhere.example") is False

    # ...nor shrink it.
    r = client.delete(f"/api/tasks/{n}/participants/member_f@vendor.example",
                      headers={"accept": "application/json"})
    assert r.status_code == 403
    assert base.task_shared_with(n, "member_f@vendor.example") is True

    # Control: the owner still can.
    _login(client, app, email="alex@example.com")
    r = client.post(f"/api/tasks/{n}/participants",
                    json={"email": "teammate@example.com"},
                    headers={"accept": "application/json"})
    assert r.status_code == 200


# ---------------------------------------------------------------------------
# Tail loading + scroll-back paging: a 300+ message thread must not be
# shipped, projected and rendered IN FULL on every open, and again on every
# 15s live-resync. It starts at the last X and lazy-loads the rest.
# ---------------------------------------------------------------------------


def _seed_messages(store, n, count):
    now = int(time.time())
    for i in range(count):
        store.append_vulcan_message(
            task_number=n, author="alex@example.com" if i % 2 else "echo",
            source="vulcan", body=f"message {i}", now=now + i,
        )


def test_detail_tail_returns_only_the_newest_n(client, store, app):
    _login(client, app)
    n = _seed_task(store)
    _seed_messages(store, n, 150)
    r = client.get(f"/api/tasks/{n}?tail=60", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["messages"]) == 60
    assert body["has_more_before"] is True
    # The newest message is present — the tail is the END of the thread.
    assert body["messages"][-1]["body"] == "message 149"
    # last_id still points at the true newest row, so the since-poll works.
    assert body["last_id"] == body["messages"][-1]["id"]


def test_detail_without_tail_is_unchanged(client, store, app):
    """Legacy callers (and small threads) keep the full-thread contract."""
    _login(client, app)
    n = _seed_task(store)
    _seed_messages(store, n, 10)
    body = client.get(f"/api/tasks/{n}", headers={"accept": "application/json"}).json()
    assert len(body["messages"]) == 10
    assert body["has_more_before"] is False


def test_before_pages_walk_the_whole_history_without_gaps_or_dupes(client, store, app):
    _login(client, app)
    n = _seed_task(store)
    _seed_messages(store, n, 150)
    tail = client.get(f"/api/tasks/{n}?tail=60",
                      headers={"accept": "application/json"}).json()
    got = list(tail["messages"])
    hops = 0
    while True:
        first = got[0]["id"]
        page = client.get(f"/api/tasks/{n}/messages?before={first}&limit=60").json()
        if not page["messages"]:
            break
        got = page["messages"] + got
        hops += 1
        if not page["has_more_before"]:
            break
        assert hops < 10, "paging must terminate"
    bodies = [m["body"] for m in got]
    assert bodies == [f"message {i}" for i in range(150)], (
        "walking back must reconstruct the exact thread — no gaps, no dupes"
    )


def test_before_page_is_ordered_ascending(client, store, app):
    """The client prepends the page as-is; a descending page would render the
    older chunk reversed."""
    _login(client, app)
    n = _seed_task(store)
    _seed_messages(store, n, 80)
    tail = client.get(f"/api/tasks/{n}?tail=20",
                      headers={"accept": "application/json"}).json()
    page = client.get(
        f"/api/tasks/{n}/messages?before={tail['messages'][0]['id']}&limit=20"
    ).json()
    ids = [m["id"] for m in page["messages"]]
    assert ids == sorted(ids)


def test_before_respects_access_control(client, store, app):
    """History paging must go through the same _can_access gate as everything
    else — an id is not a capability."""
    n = _seed_task(store)
    _seed_messages(store, n, 5)
    r = client.get(f"/api/tasks/{n}/messages?before=999999&limit=10")
    assert r.status_code == 401
