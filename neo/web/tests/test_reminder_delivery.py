"""A fired reminder is INPUT, not a note.

A morning checklist reminder that only posts its text gets nothing done: the
text lands as an echo-authored message that no part of the system treats as
something to act on.

So a reminder with a task thread must now dispatch a REAL turn through
_run_composer_message — the same contract as a composer message (a non-echo
row the reaper can retry, status='pending') — and only fall back to the old
plain echo-authored post when the turn can't be dispatched at all. The row is
authored 'reminder' (not the user: Neo asks and responds
to its own reminders), which renders as Neo but still counts
as an unanswered turn for the reaper/self-chain scans.

Hermetic: throwaway SQLite Store + fake OAuth session, same as
test_api_reminders.py.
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
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "remdel-test.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", ALEX)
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


def _make_task(client) -> int:
    body = client.post("/api/tasks", headers=JSON,
                       json={"title": "t", "message": "hi"}).json()
    tn = body.get("task_number") or body.get("task", {}).get("task_number")
    assert tn, body
    return int(tn)


def _row(tn: int | None, text: str = "check the thing and act") -> dict:
    return {"id": 1, "user_email": ALEX, "text": text, "task_number": tn,
            "tz": "America/Los_Angeles", "repeat_rule": None, "next_at": 0}


def test_a_task_reminder_dispatches_a_real_turn(client, app, monkeypatch):
    """The firing goes through the composer path: origin='reminder', authored
    'reminder' (Neo asking itself: reminder pings must not
    render under the user's name), body carrying the reminder text verbatim."""
    _login(client, app)
    tn = _make_task(client)

    import neo.web.routes.tasks as tasks_mod
    calls = []
    monkeypatch.setattr(
        tasks_mod, "_run_composer_message",
        lambda **kw: calls.append(kw) or {"user_message_id": 1,
                                          "echo_message_id": None})

    base = app.state.store._base if hasattr(app.state.store, "_base") \
        else app.state.store
    assert tasks_mod._deliver_reminder(app, base, _row(tn)) is True

    assert len(calls) == 1, calls
    kw = calls[0]
    assert kw["task"]["task_number"] == tn
    assert kw["origin"] == "reminder"
    assert kw["author"] == "reminder"
    assert kw["body"].startswith("⏰ **Reminder:**")
    assert "check the thing and act" in kw["body"]


@pytest.mark.parametrize("setter_admin,current_admin", [
    (False, True),    # a member's wake in a super admin's thread
    (False, False),   # member -> member
    (True, True),     # a super admin's own wake
])
def test_a_cross_user_reminder_is_never_authored_as_a_person(
    client, app, monkeypatch, setter_admin, current_admin,
):
    """A reminder set by someone OTHER than the thread's current requester is
    authored 'reminder' -- never the setter's email (a check-in stored under a
    member's email made the next turn treat the member as the speaker after the
    owner wrote) -- and carries the setter in the row's ``principal`` column,
    so turn_requester runs it as THAT person: not escalated to the owner, not
    re-attributed to whoever spoke last. It always runs as a real turn; the
    principal, not a note, is what stops escalation."""
    _login(client, app)
    tn = _make_task(client)

    import neo.core.workspace_guard as wg
    import neo.web.routes.tasks as tasks_mod
    other = "someone.else@example.com"
    monkeypatch.setattr(
        wg, "requester_is_super_admin",
        lambda e, store=None: (setter_admin if e == other else current_admin))
    calls = []
    monkeypatch.setattr(
        tasks_mod, "_run_composer_message",
        lambda **kw: calls.append(kw) or {"user_message_id": 1,
                                          "echo_message_id": None})

    base = app.state.store._base if hasattr(app.state.store, "_base") \
        else app.state.store
    row = _row(tn)
    row["user_email"] = other
    assert tasks_mod._deliver_reminder(app, base, row) is True
    assert calls and calls[0]["author"] == "reminder"
    assert calls[0]["principal"] == other
    assert calls[0].get("run_brain", True) is True


def test_reminder_rows_render_as_echo_not_the_user(client, app, monkeypatch):
    """The serialized thread message for a fired reminder must come back
    is_owner=False / is_participant=False (a Neo bubble), even for the task
    owner viewing their own thread."""
    _login(client, app)
    tn = _make_task(client)

    store = app.state.store
    base = store._base if hasattr(store, "_base") else store
    base.append_vulcan_message(
        task_number=tn, author="reminder", source="vulcan", kind="message",
        body="⏰ **Reminder:** check the thing", now=1,
    )
    r = client.get(f"/api/tasks/{tn}")
    assert r.status_code == 200, r.text
    msgs = r.json().get("messages") or []
    rem = [m for m in msgs if "⏰ **Reminder:**" in (m.get("body") or "")]
    assert rem, msgs
    assert rem[-1]["is_owner"] is False
    assert rem[-1]["is_participant"] is False
    # ...and it carries the flag the UI renders its own chip from, so it reads
    # as "Neo reminder", not as Neo choosing to say something.
    assert rem[-1]["is_reminder"] is True


def test_only_reminder_rows_carry_the_reminder_flag(client, app, monkeypatch):
    """Neo's own replies and the user's messages must NOT render as the
    reminder chip — the flag is keyed on the 'reminder' author alone, not on
    the body text (a human quoting "⏰ **Reminder:**" stays a human message)."""
    _login(client, app)
    tn = _make_task(client)

    store = app.state.store
    base = store._base if hasattr(store, "_base") else store
    base.append_vulcan_message(
        task_number=tn, author="echo", source="vulcan", kind="message",
        body="on it", now=1,
    )
    base.append_vulcan_message(
        task_number=tn, author=ALEX, source="vulcan", kind="message",
        body="⏰ **Reminder:** I typed this myself", now=2,
    )
    r = client.get(f"/api/tasks/{tn}")
    assert r.status_code == 200, r.text
    msgs = r.json().get("messages") or []
    assert msgs, r.text
    assert all(m.get("is_reminder") is False for m in msgs), msgs


def test_legacy_reminder_rows_are_reattributed_on_boot(client, app, tmp_path):
    """Pre-fix rows (author = the owner's email) flip to 'reminder' when the
    store next boots; a cross-user-authored reminder row is left alone."""
    _login(client, app)
    tn = _make_task(client)

    store = app.state.store
    base = store._base if hasattr(store, "_base") else store
    base.append_vulcan_message(
        task_number=tn, author=ALEX, source="vulcan", kind="message",
        body="⏰ **Reminder:** legacy ping", now=1,
    )
    base.append_vulcan_message(
        task_number=tn, author="other@example.com", source="vulcan",
        kind="message", body="⏰ **Reminder:** someone else's ping", now=2,
    )
    base.append_vulcan_message(
        task_number=tn, author=ALEX, source="vulcan", kind="message",
        body="a normal human message", now=3,
    )

    from neo.core import storage as _storage
    from neo.core.storage import Store
    _storage._reset_schema_memo()  # a new process: setup runs again
    reopened = Store(base.db_path)  # migration runs on boot
    msgs = reopened.list_vulcan_messages(tn)
    by_body = {m["body"]: m["author"] for m in msgs}
    assert by_body["⏰ **Reminder:** legacy ping"] == "reminder"
    assert by_body["⏰ **Reminder:** someone else's ping"] == "other@example.com"
    assert by_body["a normal human message"] == ALEX


def test_dispatch_failure_falls_back_to_a_plain_post(client, app, monkeypatch):
    """A broken dispatch must not lose the reminder: the old echo-authored
    thread note still lands, and the delivery still counts (True) so fire_due
    doesn't re-ping every sweep."""
    _login(client, app)
    tn = _make_task(client)

    import neo.web.routes.tasks as tasks_mod

    def _boom(**kw):
        raise RuntimeError("dispatch exploded")

    monkeypatch.setattr(tasks_mod, "_run_composer_message", _boom)

    store = app.state.store
    base = store._base if hasattr(store, "_base") else store
    assert tasks_mod._deliver_reminder(app, base, _row(tn)) is True

    msgs = base.list_vulcan_messages(tn)
    note = [m for m in msgs if "⏰ **Reminder:**" in (m.get("body") or "")]
    assert note, msgs
    assert note[-1]["author"] == "echo"


def test_a_reminder_without_a_task_never_touches_the_composer(
        client, app, monkeypatch):
    """No thread → nothing to run a turn in; the push/notify path is all
    there is, exactly as before."""
    _login(client, app)
    import neo.web.routes.tasks as tasks_mod

    def _boom(**kw):
        raise AssertionError("composer must not be called without a task")

    monkeypatch.setattr(tasks_mod, "_run_composer_message", _boom)
    # Push has no subscriptions and the email/Slack fallback is env-guarded in
    # tests, so a taskless reminder legitimately reports "not landed" here —
    # the point of this test is only that no turn was dispatched.
    base = app.state.store._base if hasattr(app.state.store, "_base") \
        else app.state.store
    tasks_mod._deliver_reminder(app, base, _row(None))
