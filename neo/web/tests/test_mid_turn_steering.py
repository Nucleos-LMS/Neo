"""Mid-turn steering, end to end: a message sent while Neo is working on the
same task lands IN the running turn, shows that it did, and is never lost
when it cannot be steered.

The gaps this closes (each test names the one it pins):

* FAST LANE FIRST. The web composer asked the small model before it asked the
  session worker, so a mid-turn follow-up ("Ok and is the chart added to
  the report?") could be answered by the fast lane, flip the task to done while the
  turn was still working, and never reach the running turn.
* NOTHING VISIBLE. A steer folded in silently; the thread's working line
  kept showing the previous activity, so the sender could not tell a steer
  from a dropped message.
* LATE STEER. A steer reaching the CLI after the model ended its turn runs as
  its own CLI turn. It arrived
  as a post-only "stray" on a session marked IDLE, so the context recycle or
  capacity eviction could close the session under it, and its answer did not
  go through the turn's delivery pipeline.
* DRAINING. A message during a restart's drain was refused; the composer then
  started a SECOND turn through its subprocess fallback while the session
  turn was still finishing, and nothing recorded the message for the resume.

Fake SDK client and fake store only — no real Claude. Paths are relative to
this file (the promotion gate runs the suite in a detached worktree).
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

import neo.web.neo_session as es  # noqa: E402
import neo.web.session_worker as sw  # noqa: E402
from neo.web.tests.test_neo_session import (  # noqa: E402
    FakeClient, FakeStore, _assistant, _drain, _result, _task, _user,
)

ALEX = "alex@example.com"


@pytest.fixture()
def session_env(monkeypatch, tmp_path):
    monkeypatch.setenv("ECHO_SESSION_WORKER", "1")
    monkeypatch.setattr(es, "_workspace_for", lambda task: tmp_path / f"task-{task['task_number']}")
    return tmp_path


async def _start(mgr, store, deliver, *, progress=None):
    await mgr.submit_turn(
        store, _task(7), "build the report", "SYS", context_prompt="CTX",
        on_turn_complete=deliver.append, on_progress=progress,
        requester_email=ALEX,
    )
    await asyncio.sleep(0.05)
    assert mgr.sessions[7].state == "streaming"


# --- visible ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_steer_shows_on_the_working_line_and_asks_for_acknowledgement(session_env):
    fake = FakeClient(auto_replies=[[_assistant("pulling numbers…")]])
    mgr = es.SessionManager(client_factory=lambda o: fake, progress_interval=3600)
    store, delivered, progress = FakeStore(), [], []
    await _start(mgr, store, delivered, progress=progress.append)

    assert await mgr.try_steer(_task(7), "use Q3 not Q2", requester_email=ALEX) is True
    assert progress[-1] == es.STEER_PROGRESS
    assert fake.queries[-1] == es.STEER_PREFIX + "use Q3 not Q2"
    assert "how you took it into account" in es.STEER_PREFIX
    fake.feed(_assistant("switched to Q3"), _result("done"))
    await _drain(mgr, 7)
    assert len(delivered) == 1 and "switched to Q3" in delivered[0]
    assert fake.interrupts == 0


@pytest.mark.asyncio
async def test_the_working_line_reaches_the_store_writer_when_no_callback(session_env):
    fake = FakeClient(auto_replies=[[_assistant("working…")]])
    mgr = es.SessionManager(client_factory=lambda o: fake, progress_interval=3600)
    store, delivered = FakeStore(), []
    await _start(mgr, store, delivered)
    seen = []
    mgr.sessions[7].current.progress_writer = SimpleNamespace(update=seen.append, finish=lambda: None)
    assert await mgr.try_steer(_task(7), "and cc Drew", requester_email=ALEX)
    assert seen == [es.STEER_PROGRESS]
    fake.feed(_result("ok"))
    await _drain(mgr, 7)


# --- late steer ------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_late_steer_is_answered_through_the_turns_own_delivery(session_env):
    """The model ended its turn before the steer reached it; the CLI runs the
    steer as its own turn. It must be ANSWERED (the steered turn's deliver),
    and the session must read as streaming while that turn runs."""
    fake = FakeClient(auto_replies=[[_assistant("working…")]])
    mgr = es.SessionManager(client_factory=lambda o: fake, progress_interval=3600)
    store, delivered = FakeStore(), []
    await _start(mgr, store, delivered)

    # The turn's last words and its result are already in the pipe when the
    # steer is sent: exactly the race.
    fake.feed(_assistant("here is the report"), _result("here is the report"))
    assert await mgr.try_steer(_task(7), "add a chart too", requester_email=ALEX)
    await asyncio.sleep(0.05)

    sess = mgr.sessions[7]
    assert len(delivered) == 1 and "here is the report" in delivered[0]
    assert sess.current is not None and not sess.current.unowned, "late steer is OWNED"
    assert sess.state == "streaming", "a running late steer is work in flight"
    assert sess.current.requester == ALEX

    fake.feed(_assistant("added the chart"), _result("added the chart"))
    await _drain(mgr, 7)
    assert delivered[1] == "added the chart", "answered via the steered turn's deliver"
    assert not [m for m in store.messages if m.get("body") == "added the chart"], \
        "not posted as a stray"


@pytest.mark.asyncio
async def test_a_late_steer_without_an_echo_is_adopted_by_timing(session_env):
    """Some CLI versions do not echo the prompt; the turn opens straight
    with assistant output. Inside the tail window it is still the steer."""
    fake = FakeClient(auto_replies=[[_assistant("working…")]])
    mgr = es.SessionManager(client_factory=lambda o: fake, progress_interval=3600)
    store, delivered = FakeStore(), []
    await _start(mgr, store, delivered)
    sess = mgr.sessions[7]
    sess.current.steered.append("x")  # it took a steer the model never saw
    fake.feed(_result("first"))
    await asyncio.sleep(0.05)
    assert sess.steer_tail is not None
    fake.feed(_assistant("answer to the steer"), _result("answer to the steer"))
    await asyncio.sleep(0.05)  # let the drain see the new turn
    await _drain(mgr, 7)
    assert delivered == ["working…", "answer to the steer"]


@pytest.mark.asyncio
async def test_an_ordinary_stray_is_still_post_only(session_env):
    """A background-task notification after a steered turn is NOT the steer."""
    fake = FakeClient(auto_replies=[[_assistant("working…")]])
    mgr = es.SessionManager(client_factory=lambda o: fake, progress_interval=3600)
    store, delivered = FakeStore(), []
    await _start(mgr, store, delivered)
    mgr.sessions[7].current.steered.append("x")
    fake.feed(_result("first"))
    await asyncio.sleep(0.05)
    fake.feed(_user("<task-notification>bg job done</task-notification>"),
              _assistant("the job finished"), _result("the job finished"))
    await asyncio.sleep(0.05)  # let the drain see the new turn
    await _drain(mgr, 7)
    assert delivered == ["working…"]
    assert any(m.get("body") == "the job finished" for m in store.messages)


@pytest.mark.asyncio
async def test_the_tail_expires(session_env, monkeypatch):
    monkeypatch.setattr(es, "STEER_TAIL_SECS", 0.0)
    fake = FakeClient(auto_replies=[[_assistant("working…")]])
    mgr = es.SessionManager(client_factory=lambda o: fake, progress_interval=3600)
    store, delivered = FakeStore(), []
    await _start(mgr, store, delivered)
    mgr.sessions[7].current.steered.append("x")
    fake.feed(_result("first"))
    await asyncio.sleep(0.05)
    fake.feed(_assistant("much later"), _result("much later"))
    await asyncio.sleep(0.05)  # let the drain see the new turn
    await _drain(mgr, 7)
    assert delivered == ["working…"]


@pytest.mark.asyncio
async def test_a_stray_turn_marks_the_session_streaming_so_nothing_closes_it(session_env):
    fake = FakeClient(auto_replies=[[_assistant("hi"), _result("hi")]])
    mgr = es.SessionManager(client_factory=lambda o: fake, progress_interval=3600)
    store, delivered = FakeStore(), []
    await mgr.submit_turn(store, _task(7), "hello", "SYS", context_prompt="CTX",
                          on_turn_complete=delivered.append, requester_email=ALEX)
    await _drain(mgr, 7)
    fake.feed(_user("<task-notification>x</task-notification>"), _assistant("still going"))
    await asyncio.sleep(0.05)
    assert mgr.sessions[7].state == "streaming"
    fake.feed(_result("done"))
    await _drain(mgr, 7)


# --- the composer: fast lane never answers a mid-turn message ---------------

def test_the_composer_skips_the_fast_lane_while_a_turn_streams():
    src = (ROOT / "neo" / "web" / "routes" / "tasks.py").read_text()
    i = src.index("def _dispatch(_tn: int = task_number")
    body = src[i:i + 4000]
    assert '_esc.status(_tn) == "streaming"' in body
    # The fast-lane guard may carry further conditions (a later change added
    # ``_origin_task is None`` for cross-task agent posts); what is pinned is
    # that ``not _mid_turn`` is one of them.
    import re
    guard = re.search(r'if origin != "reminder" and not _mid_turn(?: and [^:]+)?:', body)
    assert guard, "the fast-lane guard no longer checks not _mid_turn"
    assert guard.start() < body.index("try_fast_answer(")
    assert body.index("_mid_turn = ") < body.index("try_fast_answer(")


def test_composer_dispatch_mid_turn_goes_to_the_session_not_the_fast_lane(monkeypatch):
    """Behavioural: run the real composer with the session worker reporting
    STREAMING. The fast lane must not be consulted and the message must go to
    the session worker."""
    from neo.web import neo_session_client as esc
    from neo.web import fast_lane

    calls = {"fast": 0, "submit": []}
    monkeypatch.setattr(fast_lane, "try_fast_answer",
                        lambda *a, **k: calls.__setitem__("fast", calls["fast"] + 1) or "FAST")
    monkeypatch.setattr(esc, "available", lambda: True)
    monkeypatch.setattr(esc, "status", lambda tn: "streaming")
    monkeypatch.setattr(esc, "submit", lambda tn, body, **kw: calls["submit"].append(body) or True)
    _run_composer(monkeypatch, "Ok and is the chart added to the report?")
    assert calls["fast"] == 0
    assert calls["submit"] == ["Ok and is the chart added to the report?"]

    # And when nothing is streaming the fast lane is consulted as before.
    calls.update(fast=0, submit=[])
    monkeypatch.setattr(esc, "status", lambda tn: "idle")
    _run_composer(monkeypatch, "thanks!")
    assert calls["fast"] == 1


def _run_composer(monkeypatch, body: str):
    import neo.web.routes.tasks as T
    from neo.core.storage import Store

    monkeypatch.setattr(T, "_COMPOSER_RUN_SYNC", True, raising=False)
    monkeypatch.setattr(T, "_ensure_workspace_owned", lambda task: None, raising=False)
    st = Store(Path(tempfile.mktemp(suffix=".db")))
    tn, _ = st.get_or_create_task(thread_ts="web-s", session_uuid="u", conversation_id=None,
                                   local_task_id="web-s", user_message="hi", now=1000,
                                   task_kind="dm_claude", owner_email=ALEX)
    monkeypatch.setattr(T, "mirror_to_channels", lambda *a, **k: None)
    task = dict(st.get_task(tn)); task["ai_title"] = "Report edits"
    app = SimpleNamespace(state=SimpleNamespace(store=st))
    T._run_composer_message(app=app, store=st, task=task, body=body)


# --- draining: hold, never a second concurrent turn, never lost -------------

class _Mgr:
    def __init__(self):
        self.sessions = {}
        self.calls = []

    async def try_steer(self, task, prompt, *, requester_email=None):
        return False

    async def submit_turn(self, store, task, prompt, system_prompt, **kw):
        self.calls.append({"prompt": prompt, **kw})


def _store():
    from neo.core.storage import Store
    st = Store(Path(tempfile.mktemp(suffix=".db")))
    tn, _ = st.get_or_create_task(thread_ts="web-d", session_uuid="u", conversation_id=None,
                                   local_task_id="web-d", user_message="x", now=1000,
                                   task_kind="dm_claude")
    return st, tn


def _worker(st, m, tmp_path):
    w = sw.SessionWorker(store=st, manager=m, sock_path=str(tmp_path / "w.sock"))
    w._build_turn = lambda task, prompt: {"system_prompt": "S", "context_prompt": "C",
                                          "deliver": lambda *a, **k: None}
    w._requester_of = lambda task: ALEX
    return w


def test_a_message_during_drain_is_held_and_survives_the_running_turns_delivery(tmp_path):
    st, tn = _store(); m = _Mgr(); w = _worker(st, m, tmp_path)
    # A turn is running and recorded.
    asyncio.run(w._run_turn(st.get_task(tn), "build the deck"))
    deliver = m.calls[0]["on_turn_complete"]
    w._draining = True
    resp = asyncio.run(w.handle_request({"op": "turn", "task_number": tn, "prompt": "and add slide 9"}))
    assert resp == {"ok": True, "accepted": True, "held": True}, "never refused into a 2nd turn"
    assert len(m.calls) == 1, "nothing ran here"
    assert "and add slide 9" in st.list_inflight_turns()[0]["prompt"]
    # The running turn finishes inside the drain window and clears its row…
    deliver("the deck")
    rows = st.list_inflight_turns()
    # …but the held message is still recorded for the next worker.
    assert [r["prompt"] for r in rows] == ["and add slide 9"]


def test_a_held_message_is_resumed_by_the_next_worker(tmp_path):
    st, tn = _store(); m = _Mgr(); w = _worker(st, m, tmp_path)
    w._draining = True
    asyncio.run(w.handle_request({"op": "turn", "task_number": tn, "prompt": "ping the vendor"}))
    m2 = _Mgr(); w2 = _worker(st, m2, tmp_path)


    async def _go():
        out = await w2.resume_inflight()
        await asyncio.gather(*list(w2._turn_tasks))
        return out

    assert asyncio.run(_go()) == [tn]
    assert m2.calls and m2.calls[0]["prompt"].endswith("ping the vendor")


# --- Claude Code kill ---------------------------------
# This file unit-tests the warm Claude SESSION layer (neo_session and the
# machinery over it). Since the kill, engine.decide routes every Claude turn
# — the default included — to Neo's own loop, and submit_turn correctly
# DECLINES it; the session layer only runs behind the operator break-glass
# env. Pinning it here keeps the recovery path tested without weakening the
# cutover: no production code reads this, and the cutover's own contract is
# pinned in test_engine_seam / test_model_picker / test_neo_claude_provider.
import pytest as _pytest


@_pytest.fixture(autouse=True)
def _claude_code_break_glass(monkeypatch):
    monkeypatch.setenv("ECHO_CLAUDE_CODE_FALLBACK", "1")
