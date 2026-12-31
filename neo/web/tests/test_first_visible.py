"""Lane 5.2 — the latency budget's metric: accepted → FIRST VISIBLE output.

Delivery time can be minutes on a healthy long turn; the number that
measures "Neo went silent" is how long before the requester could see
ANYTHING — a streamed beat, the activity line, a preview delta. One
``first_visible_ms`` per turn row, p50/p90 on /healthz via
``turn_latency_summary``.

The pump has four independent fire points and each test here isolates ONE,
so dropping any single ``mark_visible`` call fails exactly one test:
streamed beat (partial wrap), tool-call progress emit, interval tick, and
live-preview delta. Isolation levers: ``progress_interval=float("inf")``
kills the interval tick (``last_progress`` starts at 0.0, so any FINITE
interval gets a free first tick off monotonic time); a thinking-only block
has neither ``.text`` nor ``.name`` so only the tick can fire; preview
deltas are asserted BEFORE any assistant message is fed.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT), str(Path(__file__).parent)):
    if p not in sys.path:
        sys.path.insert(0, p)

import neo.web.neo_session as es  # noqa: E402
import neo.web.session_worker as sw  # noqa: E402

from test_neo_session import (  # noqa: E402
    FakeClient,
    FakeStore,
    _assistant,
    _drain,
    _result,
    _task,
)
from test_session_worker import FakeManager  # noqa: E402
from test_session_worker import FakeStore as WorkerFakeStore  # noqa: E402


@pytest.fixture()
def session_env(monkeypatch, tmp_path):
    monkeypatch.setenv("ECHO_SESSION_WORKER", "1")
    monkeypatch.setattr(
        es, "_workspace_for",
        lambda task: tmp_path / f"task-{task['task_number']}",
    )
    return tmp_path


# --------------------------------------------------------------------------- #
# Storage: the column and the percentiles                                      #
# --------------------------------------------------------------------------- #

def test_summary_reports_first_visible_percentiles():
    from neo.core.storage import Store

    st = Store(Path(tempfile.mktemp(suffix=".db")))
    for i, fv in enumerate([800, 1200, 2000, 9000]):
        st.log_turn_timing(1, started_at=1000 + i, delivered_at=1100 + i,
                           cold=False, first_visible_ms=fv)
    # A turn that streamed nothing before the final has no stamp — it must
    # not drag the percentile to zero.
    st.log_turn_timing(1, started_at=2000, delivered_at=2100, cold=False)

    s = st.turn_latency_summary()
    assert s["first_visible"]["n"] == 4
    assert s["first_visible"]["p50_ms"] in (1200, 2000)
    assert s["first_visible"]["p90_ms"] == 9000


# --------------------------------------------------------------------------- #
# neo_session: fired once, at the first thing a user could see                #
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_first_streamed_beat_fires_the_callback_exactly_once(session_env):
    """inf interval + no tools + no deltas: the partial wrap is the ONLY
    path that can stamp — dropping the wrap fails this, and a second beat
    restamping fails the == [1]."""
    fake = FakeClient(auto_replies=[[
        _assistant("first beat"),
        _assistant("second beat"),
        _result("final"),
    ]])
    mgr = es.SessionManager(
        client_factory=lambda o: fake, progress_interval=float("inf"),
    )
    store, stamps, partials = FakeStore(), [], []
    await mgr.submit_turn(
        store, _task(31), "hi", "SYS", context_prompt="CTX",
        on_partial=partials.append,
        on_first_visible=lambda: stamps.append(1),
        on_turn_complete=lambda t: None,
    )
    await _drain(mgr, 31)

    assert len(partials) >= 2, "both beats should have streamed"
    assert stamps == [1], f"fired {len(stamps)} times, want exactly once"


@pytest.mark.asyncio
async def test_the_activity_line_counts_as_visible_without_any_beat(session_env):
    """inf interval + no prose: the tool-call progress emit is the ONLY
    path — a turn that opens with tool work became visible the moment the
    activity line went out."""
    from claude_agent_sdk import AssistantMessage, ToolUseBlock

    tool = AssistantMessage(
        content=[ToolUseBlock(id="t1", name="Bash", input={"command": "ls"})],
        model="test-model",
    )
    fake = FakeClient(auto_replies=[[tool, _result("done")]])
    mgr = es.SessionManager(
        client_factory=lambda o: fake, progress_interval=float("inf"),
    )
    store, stamps = FakeStore(), []
    await mgr.submit_turn(
        store, _task(32), "hi", "SYS", context_prompt="CTX",
        on_first_visible=lambda: stamps.append(1),
        on_turn_complete=lambda t: None,
    )
    await _drain(mgr, 32)

    assert stamps == [1]


@pytest.mark.asyncio
async def test_interval_tick_counts_as_visible_without_text_or_tools(session_env):
    """A thinking-only stretch (no .text, no .name blocks) stamps via the
    interval-tick re-render — the only reachable path here, since the block
    feeds neither the accumulator nor the tool branch."""
    from types import SimpleNamespace

    from claude_agent_sdk import AssistantMessage

    thinking = AssistantMessage(
        content=[SimpleNamespace(thinking="let me consider")],
        model="test-model",
    )
    fake = FakeClient(auto_replies=[[thinking, _result("done")]])
    mgr = es.SessionManager(client_factory=lambda o: fake, progress_interval=0.0)
    store, stamps = FakeStore(), []
    await mgr.submit_turn(
        store, _task(33), "hi", "SYS", context_prompt="CTX",
        on_first_visible=lambda: stamps.append(1),
        on_turn_complete=lambda t: None,
    )
    await _drain(mgr, 33)

    assert stamps == [1]


@pytest.mark.asyncio
async def test_preview_delta_counts_as_visible_before_any_beat(
    session_env, monkeypatch
):
    """Flag ON: the stamp must exist after the first delta and BEFORE any
    assistant message is fed — with an inf interval nothing else can have
    fired, so this isolates the preview branch's mark."""
    import asyncio
    import time as _time

    from test_neo_session import LiveFakeStore, _stream_event

    monkeypatch.setenv("ECHO_STREAM_PREVIEW", "1")
    fake = FakeClient(auto_replies=[[]])  # stream stays open mid-turn
    mgr = es.SessionManager(
        client_factory=lambda o: fake, progress_interval=float("inf"),
    )
    store, stamps = LiveFakeStore(), []
    await mgr.submit_turn(
        store, _task(34), "hi", "SYS", context_prompt="CTX",
        on_first_visible=lambda: stamps.append(1),
        on_turn_complete=lambda t: None,
    )
    head = "A streamed head long enough to clear the preview gate easily.\n"
    fake.feed(
        _stream_event({"type": "content_block_start", "index": 0,
                       "content_block": {"type": "text"}}),
        _stream_event({"type": "content_block_delta", "index": 0,
                       "delta": {"type": "text_delta", "text": head}}),
    )
    deadline = _time.time() + 2.0
    while _time.time() < deadline and not stamps:
        await asyncio.sleep(0.005)
    assert stamps == [1], "the delta alone should have stamped first-visible"

    fake.feed(_assistant(head + "And the close."), _result(""))
    await _drain(mgr, 34)
    assert stamps == [1]


# --------------------------------------------------------------------------- #
# session_worker: the stamp reaches the turn_timings row                       #
# --------------------------------------------------------------------------- #

def test_worker_logs_first_visible_ms_when_the_turn_became_visible(
    tmp_path, monkeypatch
):
    timings: list[dict] = []
    store = WorkerFakeStore({41: {"task_number": 41, "status": "pending"}})
    store.log_turn_timing = lambda tn, **kw: timings.append({"tn": tn, **kw})
    worker = sw.SessionWorker(
        store=store, manager=FakeManager(), sock_path=str(tmp_path / "x.sock")
    )
    monkeypatch.setattr(
        worker._es, "_workspace_for", lambda task: tmp_path / "ws", raising=False
    )
    import neo.web.routes.tasks as tasks_mod
    monkeypatch.setattr(
        tasks_mod, "_deliver_neo_reply",
        lambda *a, **kw: True, raising=False,
    )

    built = worker._build_turn({"task_number": 41, "owner_email": "n@x.com"}, "hi")
    assert callable(built.get("on_first_visible"))

    built["on_first_visible"]()  # the pump saw a first beat
    built["on_first_visible"]()  # a second call must not restamp
    built["deliver"]("the answer")

    assert len(timings) == 1
    assert timings[0]["first_visible_ms"] is not None
    assert timings[0]["first_visible_ms"] >= 0


def test_worker_logs_null_when_nothing_streamed(tmp_path, monkeypatch):
    timings: list[dict] = []
    store = WorkerFakeStore({42: {"task_number": 42, "status": "pending"}})
    store.log_turn_timing = lambda tn, **kw: timings.append({"tn": tn, **kw})
    worker = sw.SessionWorker(
        store=store, manager=FakeManager(), sock_path=str(tmp_path / "x.sock")
    )
    monkeypatch.setattr(
        worker._es, "_workspace_for", lambda task: tmp_path / "ws", raising=False
    )
    import neo.web.routes.tasks as tasks_mod
    monkeypatch.setattr(
        tasks_mod, "_deliver_neo_reply",
        lambda *a, **kw: True, raising=False,
    )

    built = worker._build_turn({"task_number": 42, "owner_email": "n@x.com"}, "hi")
    built["deliver"]("the answer")  # delivered with no visible beat first

    assert len(timings) == 1
    assert timings[0]["first_visible_ms"] is None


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
