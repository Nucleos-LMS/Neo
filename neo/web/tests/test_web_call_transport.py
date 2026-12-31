"""The web-app-originated CALL — phase 1 of "one thread, many transports".

The claim this file has to defend is the phase's acceptance criterion: a call
is *indistinguishable in the store from a typed web task*. So the tests are
mostly comparisons against what typing produces, not assertions about call
plumbing in isolation — ``test_spoken_turn_row_is_identical_to_a_typed_one``
is the one that would actually catch a transport quietly growing its own
conversation shape.

Hermetic: throwaway SQLite Store, forged allowlist session, every env var the
app reads PINNED (never inherited — see the fixture), and the brain itself
monkeypatched out (``_run_composer_message`` is the composer's own function —
we assert the transport CALLS it, and never run Claude).
"""
from __future__ import annotations

from neo.core.legacy_names import LEGACY_PRIMARY_AUTHOR
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

from .route_paths import mounted_paths  # noqa: E402

ALEX = "alex@example.com"
OTHER = "teammate@example.com"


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
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "calls-test.db"))
    # Cross-tenant isolation only EXISTS when the multi-user flag is on: with
    # it off, _can_access_task() returns True for every signed-in user by
    # design (back-compat), so "someone else's thread" is not a concept yet.
    # Pin it rather than inherit it — unpinned, this file passed only on a
    # shell that happened to export VULCAN_MULTI_USER and failed inside the
    # promotion gate's worktree, which exports nothing. Same trap as
    # test_api_reminders / test_api_chat, hit again here and
    # caught only by the gate, three refusals deep.
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ALEX},{OTHER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    return {"db_path": tmp_path / "calls-test.db"}


@pytest.fixture
def app(vulcan_env):
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


@pytest.fixture(autouse=True)
def no_brain(monkeypatch):
    """Replace the Claude dispatch with a recorder. The REAL append still runs
    (that's the point — the row must be the composer's row), but nothing
    spawns a run."""
    from neo.web.routes import tasks as tasks_mod

    calls: list[dict] = []
    real = tasks_mod._run_composer_message

    def fake(*, app, store, task, body, source="web", origin="web", author=None):
        calls.append({"body": body, "source": source, "origin": origin,
                      "author": author, "task": task["task_number"]})
        now = int(__import__("time").time())
        mid = store.append_vulcan_message(
            task_number=task["task_number"], author=(author or LEGACY_PRIMARY_AUTHOR),
            source=source, body=body, now=now,
        )
        store.update_task(task["task_number"], status="pending", now=now)
        return {"user_message_id": mid, "echo_message_id": None}

    monkeypatch.setattr(tasks_mod, "_run_composer_message", fake)
    fake.recorded = calls          # type: ignore[attr-defined]
    fake.real = real               # type: ignore[attr-defined]
    return fake


def _login(client, app, email: str = ALEX):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _start(client, **body):
    return client.post("/api/calls", json=body)


# --------------------------------------------------------------------------- #
# Mounting + auth                                                             #
# --------------------------------------------------------------------------- #

def test_call_routes_are_mounted(app):
    paths = mounted_paths(app)
    assert "/api/calls" in paths
    assert "/api/calls/{call_id}/turn" in paths
    assert "/api/calls/{call_id}/end" in paths


@pytest.mark.parametrize("method,path", [
    ("post", "/api/calls"),
    ("post", "/api/calls/wc-x/turn"),
    ("post", "/api/calls/wc-x/end"),
    ("get", "/api/calls/wc-x"),
])
def test_anonymous_is_refused(client, method, path):
    r = (client.get(path) if method == "get" else client.post(path, json={}))
    assert r.status_code == 401, r.text


# --------------------------------------------------------------------------- #
# Starting a call                                                             #
# --------------------------------------------------------------------------- #

def test_start_mints_a_task(client, app):
    _login(client, app)
    r = _start(client)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["minted"] is True
    assert data["call_id"].startswith("wc-")
    task = app.state.store.get_task(data["task_number"])
    assert task is not None


def test_minted_task_is_an_ordinary_web_task(client, app):
    """The acceptance criterion, at the task level: a call-minted thread and a
    +New thread must agree on every field that describes WHAT KIND of thread
    this is."""
    _login(client, app)
    typed = client.post("/api/tasks").json()["task_number"]
    called = _start(client).json()["task_number"]
    store = app.state.store
    t, c = store.get_task(typed), store.get_task(called)
    for field in ("task_kind", "owner_email", "status"):
        assert t[field] == c[field], field
    assert str(c["thread_ts"]).startswith("web-")


def test_start_can_attach_to_an_existing_thread(client, app):
    _login(client, app)
    task_number = client.post("/api/tasks").json()["task_number"]
    r = _start(client, task_number=task_number)
    assert r.status_code == 200, r.text
    assert r.json()["task_number"] == task_number
    assert r.json()["minted"] is False


def test_second_live_call_on_one_thread_is_refused(client, app):
    """Two transports talking into one thread interleave into a transcript
    nobody can read — so ANOTHER person's live call on the thread refuses."""
    import time as _t
    _login(client, app)
    task_number = client.post("/api/tasks").json()["task_number"]
    store = app.state.store
    store.start_web_call(call_id="wc-someone-else", task_number=task_number,
                         owner_email=OTHER, transport="web", minted=False,
                         now=int(_t.time()))
    r = _start(client, task_number=task_number)
    assert r.status_code == 409, r.text
    assert r.json()["call_id"] == "wc-someone-else"
    # ...but once that call hangs up, the thread is callable again.
    store.end_web_call("wc-someone-else", reason="hangup", now=int(_t.time()))
    assert _start(client, task_number=task_number).status_code == 200


def test_your_own_live_call_is_handed_back_not_refused(client, app):
    """A reload / voice jump back started a call on a
    thread whose previous call was still open. The 409 left the browser with
    no call id, so no turn was recorded and the call never ended."""
    _login(client, app)
    task_number = client.post("/api/tasks").json()["task_number"]
    first = _start(client, task_number=task_number).json()
    r = _start(client, task_number=task_number)
    assert r.status_code == 200, r.text
    assert r.json()["call_id"] == first["call_id"]
    assert r.json()["resumed"] is True
    # The handed-back id is a working call: a turn lands on it.
    t = client.post(f"/api/calls/{first['call_id']}/turn", json={"body": "still there?"})
    assert t.status_code == 200, t.text


def test_your_own_stale_call_is_closed_and_a_fresh_one_opened(client, app):
    """An open call that has gone quiet past the spoken window would make the
    next turn typed-shape. Close it and start a fresh one, so it is spoken."""
    import time as _t
    from neo.web.routes.tasks import SPOKEN_LIVE_WINDOW_SECS, _turn_is_spoken
    _login(client, app)
    task_number = client.post("/api/tasks").json()["task_number"]
    store = app.state.store
    old = int(_t.time()) - SPOKEN_LIVE_WINDOW_SECS - 60
    store.start_web_call(call_id="wc-left-open", task_number=task_number,
                         owner_email=ALEX, transport="web", minted=False, now=old)
    assert _turn_is_spoken(store, task_number) is False
    r = _start(client, task_number=task_number)
    assert r.status_code == 200, r.text
    assert r.json()["call_id"] != "wc-left-open"
    assert store.get_web_call("wc-left-open")["ended_at"] is not None
    assert _turn_is_spoken(store, task_number) is True


def test_cannot_attach_to_another_persons_thread(client, app):
    _login(client, app, OTHER)
    theirs = client.post("/api/tasks").json()["task_number"]
    client.get("/logout", follow_redirects=False)
    _login(client, app, ALEX)
    r = _start(client, task_number=theirs)
    assert r.status_code == 404, r.text


def test_bad_task_number_is_a_400(client, app):
    _login(client, app)
    assert _start(client, task_number="not-a-number").status_code == 400


# --------------------------------------------------------------------------- #
# Turns — the heart of it                                                     #
# --------------------------------------------------------------------------- #

def test_turn_posts_through_the_composer(client, app, no_brain):
    _login(client, app)
    call = _start(client).json()
    r = client.post(f"/api/calls/{call['call_id']}/turn",
                    json={"body": "what's on my calendar tomorrow", "asr_ms": 420})
    assert r.status_code == 200, r.text
    assert len(no_brain.recorded) == 1
    assert no_brain.recorded[0]["body"] == "what's on my calendar tomorrow"
    assert no_brain.recorded[0]["author"] == ALEX


def test_spoken_turn_row_is_identical_to_a_typed_one(client, app):
    """THE acceptance test. Speak a turn into one thread, type the same words
    into another, and compare the stored rows field by field. Any divergence
    here means a call has started being its own kind of conversation — which
    is the thing this whole phase exists to prevent."""
    _login(client, app)
    spoken_task = _start(client).json()
    client.post(f"/api/calls/{spoken_task['call_id']}/turn",
                json={"body": "book me a dentist"})

    typed_task = client.post("/api/tasks").json()["task_number"]
    r = client.post(f"/tasks/{typed_task}/message", data={"body": "book me a dentist"})
    assert r.status_code == 200, r.text

    store = app.state.store
    spoken = store.list_vulcan_messages(spoken_task["task_number"])
    typed = store.list_vulcan_messages(typed_task)
    assert len(spoken) == 1 and len(typed) == 1
    for field in ("author", "source", "kind", "body", "draft_id", "action_id"):
        assert spoken[0][field] == typed[0][field], field


def test_turn_can_record_an_already_posted_message(client, app, no_brain):
    """The browser's mode: it sends through the ordinary composer (keeping the
    optimistic bubble, retry and poll-cursor behaviour) and then tells the call
    which row that was. No second send path."""
    _login(client, app)
    call = _start(client, task_number=client.post("/api/tasks").json()["task_number"]).json()
    posted = client.post(f"/tasks/{call['task_number']}/message",
                         data={"body": "spoken out loud"})
    mid = posted.json()["user_message_id"]
    before = len(no_brain.recorded)
    r = client.post(f"/api/calls/{call['call_id']}/turn",
                    json={"message_id": mid, "asr_ms": 300})
    assert r.status_code == 200, r.text
    assert r.json()["user_message_id"] == mid
    # Recording must NOT run the brain a second time.
    assert len(no_brain.recorded) == before
    # ...and exactly one row exists for those words.
    rows = app.state.store.list_vulcan_messages(call["task_number"])
    assert [m["body"] for m in rows] == ["spoken out loud"]


def test_recorded_turn_counts_toward_the_summary(client, app):
    _login(client, app)
    call = _start(client, task_number=client.post("/api/tasks").json()["task_number"]).json()
    mid = client.post(f"/tasks/{call['task_number']}/message",
                      data={"body": "hi"}).json()["user_message_id"]
    client.post(f"/api/calls/{call['call_id']}/turn", json={"message_id": mid})
    r = client.post(f"/api/calls/{call['call_id']}/end", json={})
    assert r.json()["stats"]["turns"] == 1


def test_turn_cannot_point_at_another_threads_message(client, app):
    """A call must not be usable to claim a row in a thread it isn't on."""
    _login(client, app)
    other_task = client.post("/api/tasks").json()["task_number"]
    foreign = client.post(f"/tasks/{other_task}/message",
                          data={"body": "elsewhere"}).json()["user_message_id"]
    call = _start(client).json()
    r = client.post(f"/api/calls/{call['call_id']}/turn", json={"message_id": foreign})
    assert r.status_code == 404, r.text


def test_turn_cannot_point_at_an_echo_row(client, app):
    """A turn is something the human said. Pointing one at Neo's own reply
    would measure the wrong interval and inflate the turn count."""
    _login(client, app)
    call = _start(client).json()
    store = app.state.store
    import time as _t
    echo_row = store.append_vulcan_message(
        task_number=call["task_number"], author="echo", source="vulcan",
        body="I can help with that", now=int(_t.time()),
    )
    r = client.post(f"/api/calls/{call['call_id']}/turn",
                    json={"message_id": echo_row})
    assert r.status_code == 400, r.text


def test_turn_refuses_body_and_message_id_together(client, app):
    _login(client, app)
    call = _start(client).json()
    r = client.post(f"/api/calls/{call['call_id']}/turn",
                    json={"body": "hi", "message_id": 1})
    assert r.status_code == 400, r.text


def test_turn_is_refused_after_hangup(client, app):
    _login(client, app)
    call = _start(client).json()
    client.post(f"/api/calls/{call['call_id']}/end", json={})
    r = client.post(f"/api/calls/{call['call_id']}/turn", json={"body": "still there?"})
    assert r.status_code == 409, r.text


def test_empty_and_oversized_turns_are_refused(client, app):
    _login(client, app)
    call = _start(client).json()
    assert client.post(f"/api/calls/{call['call_id']}/turn",
                       json={"body": "   "}).status_code == 400
    assert client.post(f"/api/calls/{call['call_id']}/turn",
                       json={"body": "x" * 9000}).status_code == 413


def test_turn_on_another_persons_call_is_not_found(client, app):
    _login(client, app, OTHER)
    theirs = _start(client).json()
    client.get("/logout", follow_redirects=False)
    _login(client, app, ALEX)
    r = client.post(f"/api/calls/{theirs['call_id']}/turn", json={"body": "hi"})
    assert r.status_code == 404, r.text


# --------------------------------------------------------------------------- #
# Hangup + the summary row                                                    #
# --------------------------------------------------------------------------- #

def test_end_writes_a_summary_row_into_the_thread(client, app):
    _login(client, app)
    call = _start(client).json()
    client.post(f"/api/calls/{call['call_id']}/turn", json={"body": "hello"})
    r = client.post(f"/api/calls/{call['call_id']}/end", json={"reason": "hangup"})
    assert r.status_code == 200, r.text
    rows = app.state.store.list_vulcan_messages(call["task_number"])
    summary = [m for m in rows if m["kind"] == "call"]
    assert len(summary) == 1
    assert "1 turn" in summary[0]["body"]
    # Not a message: the "did Neo answer?" scans must not count it.
    assert summary[0]["kind"] != "message"


def test_a_call_with_no_turns_leaves_no_trace(client, app):
    """Tapped call, said nothing, hung up — that should not litter the thread
    with an empty marker."""
    _login(client, app)
    call = _start(client).json()
    client.post(f"/api/calls/{call['call_id']}/end", json={})
    rows = app.state.store.list_vulcan_messages(call["task_number"])
    assert [m for m in rows if m["kind"] == "call"] == []


def test_end_is_idempotent(client, app):
    """The browser legitimately ends a call twice: hangup, then page unload."""
    _login(client, app)
    call = _start(client).json()
    client.post(f"/api/calls/{call['call_id']}/turn", json={"body": "hello"})
    first = client.post(f"/api/calls/{call['call_id']}/end", json={})
    second = client.post(f"/api/calls/{call['call_id']}/end", json={})
    assert first.status_code == second.status_code == 200
    assert second.json().get("already_ended") is True
    rows = app.state.store.list_vulcan_messages(call["task_number"])
    assert len([m for m in rows if m["kind"] == "call"]) == 1


def test_summary_meta_carries_the_numbers(client, app):
    _login(client, app)
    call = _start(client).json()
    for _ in range(3):
        client.post(f"/api/calls/{call['call_id']}/turn", json={"body": "hi"})
    client.post(f"/api/calls/{call['call_id']}/end", json={})
    import json as _json
    rows = app.state.store.list_vulcan_messages(call["task_number"])
    meta = _json.loads([m for m in rows if m["kind"] == "call"][0]["draft_meta_json"])
    assert meta["turns"] == 3
    assert meta["call_id"] == call["call_id"]
    assert meta["transport"] == "web"


def test_summary_row_is_projected_to_the_client(client, app):
    """An unknown kind renders as nothing in the SPA, so the row has to arrive
    with its meta parsed or the call would silently vanish from the replay."""
    _login(client, app)
    call = _start(client).json()
    client.post(f"/api/calls/{call['call_id']}/turn", json={"body": "hi"})
    client.post(f"/api/calls/{call['call_id']}/end", json={})
    r = client.get(f"/api/tasks/{call['task_number']}")
    assert r.status_code == 200, r.text
    msgs = r.json().get("messages") or []
    summary = [m for m in msgs if m.get("kind") == "call"]
    assert len(summary) == 1, msgs
    assert summary[0]["draft_meta"]["turns"] == 1


# --------------------------------------------------------------------------- #
# Latency instrumentation                                                     #
# --------------------------------------------------------------------------- #

def test_turn_records_a_latency_sample(client, app):
    _login(client, app)
    call = _start(client).json()
    r = client.post(f"/api/calls/{call['call_id']}/turn",
                    json={"body": "hello", "asr_ms": 380})
    turn_id = r.json()["turn_id"]
    client.post(f"/api/calls/{call['call_id']}/turn/{turn_id}/reply",
                json={"reply_ms": 2100})
    stats = client.get(f"/api/calls/{call['call_id']}").json()["stats"]
    assert stats["turns"] == 1
    assert stats["asr_ms_median"] == 380
    assert stats["reply_ms_median"] == 2100


def test_absurd_latency_samples_are_dropped(client, app):
    """One bad clock must not poison a median."""
    _login(client, app)
    call = _start(client).json()
    r = client.post(f"/api/calls/{call['call_id']}/turn",
                    json={"body": "hello", "asr_ms": -5})
    assert r.status_code == 200
    turn_id = r.json()["turn_id"]
    bad = client.post(f"/api/calls/{call['call_id']}/turn/{turn_id}/reply",
                      json={"reply_ms": 99_999_999})
    assert bad.status_code == 400
    stats = client.get(f"/api/calls/{call['call_id']}").json()["stats"]
    assert stats["asr_ms_median"] is None
    assert stats["reply_ms_median"] is None


def test_reply_latency_is_only_set_once(client, app):
    _login(client, app)
    call = _start(client).json()
    turn_id = client.post(f"/api/calls/{call['call_id']}/turn",
                          json={"body": "hello"}).json()["turn_id"]
    client.post(f"/api/calls/{call['call_id']}/turn/{turn_id}/reply", json={"reply_ms": 1500})
    client.post(f"/api/calls/{call['call_id']}/turn/{turn_id}/reply", json={"reply_ms": 9000})
    stats = client.get(f"/api/calls/{call['call_id']}").json()["stats"]
    assert stats["reply_ms_median"] == 1500


def test_median_not_mean(client, app):
    """One 40s tool turn should not characterize a call of 2s turns."""
    _login(client, app)
    call = _start(client).json()
    for ms in (2000, 2100, 40000):
        tid = client.post(f"/api/calls/{call['call_id']}/turn",
                          json={"body": "hi"}).json()["turn_id"]
        client.post(f"/api/calls/{call['call_id']}/turn/{tid}/reply", json={"reply_ms": ms})
    stats = client.get(f"/api/calls/{call['call_id']}").json()["stats"]
    assert stats["reply_ms_median"] == 2100
    assert stats["reply_ms_max"] == 40000


def test_get_call_reports_live_then_ended(client, app):
    _login(client, app)
    call = _start(client).json()
    assert client.get(f"/api/calls/{call['call_id']}").json()["live"] is True
    client.post(f"/api/calls/{call['call_id']}/end", json={})
    body = client.get(f"/api/calls/{call['call_id']}").json()
    assert body["live"] is False
    assert body["ended_at"] is not None


def test_unknown_call_is_not_found(client, app):
    _login(client, app)
    assert client.get("/api/calls/wc-nope").status_code == 404


# --------------------------------------------------------------------------- #
# Nothing posts to Slack                                                      #
# --------------------------------------------------------------------------- #

def test_call_does_not_post_to_slack(client, app, monkeypatch):
    """The phase-1 promise. A call-minted thread inherits the person's own
    mirror setting (default off) exactly like a typed thread — it never forces
    a Slack thread the way the PSTN agent does."""
    posted: list = []
    import neo.channels.slack.slack_api as slack_api
    monkeypatch.setattr(slack_api, "post_message",
                        lambda *a, **k: posted.append(a) or {"ts": "1.0"})
    monkeypatch.setattr(slack_api, "resolve_user", lambda *a, **k: "U123")
    _login(client, app)
    call = _start(client).json()
    client.post(f"/api/calls/{call['call_id']}/turn", json={"body": "hello"})
    client.post(f"/api/calls/{call['call_id']}/end", json={})
    assert posted == []


@pytest.mark.parametrize("path", ["end", "turn", "turn/1/reply"])
def test_a_person_the_thread_is_shared_with_does_not_act_in_the_callers_call(client, app, no_brain, path):
    """Reading the thread is not holding the phone: somebody it is shared with
    could hang up on the caller, or put words and numbers on their call."""
    _login(client, app)
    call = _start(client).json()
    said = client.post(f"/api/calls/{call['call_id']}/turn", json={"body": "hello"}).json()
    app.state.store.share_task(call["task_number"], OTHER, shared_by=ALEX)
    client.get("/logout", follow_redirects=False)
    _login(client, app, OTHER)
    path = path.replace("/1/", f"/{said['turn_id']}/")
    r = client.post(f"/api/calls/{call['call_id']}/{path}", json={"body": "hi", "reply_ms": 5})
    assert r.status_code == 403, r.text
    now = client.get(f"/api/calls/{call['call_id']}").json()
    assert now["live"] is True and now["stats"]["turns"] == 1
    assert app.state.store.web_call_turn_rows(call["call_id"])[0]["reply_ms"] is None
    assert len(no_brain.recorded) == 1


@pytest.mark.parametrize("quiet, unreadable, over", [
    (3 * 3600, False, True), (30 * 60, False, False), (3 * 3600, True, False)])
def test_somebody_elses_call_ends_only_when_it_was_left_behind(
        client, app, monkeypatch, quiet, unreadable, over):
    """Only its owner can end a call, so one they walked away from must run out. One
    that is only quiet, or cannot be read just now, is still theirs."""
    import time as _t
    _login(client, app)
    task_number = client.post("/api/tasks").json()["task_number"]
    store = app.state.store
    store.start_web_call(call_id="wc-walked-away", task_number=task_number,
                         owner_email=OTHER, transport="web", minted=False,
                         now=int(_t.time()) - quiet)
    if unreadable:
        def locked(self, call_id):
            raise RuntimeError("database is locked")
        monkeypatch.setattr(type(store), "web_call_turn_rows", locked)
    r = _start(client, task_number=task_number)
    assert r.status_code == (200 if over else 409), r.text
    assert (store.get_web_call("wc-walked-away")["ended_at"] is not None) is over


def test_another_threads_agent_is_not_the_person_on_the_call(client, app):
    import time as _t
    _login(client, app)
    call = _start(client).json()
    mid = app.state.store.append_vulcan_message(
        task_number=call["task_number"], author="task:77", source="web",
        body="Task 77 here", now=int(_t.time()))
    r = client.post(f"/api/calls/{call['call_id']}/turn", json={"message_id": mid})
    assert r.status_code == 400 and r.json()["error"] == "not_a_user_message"
