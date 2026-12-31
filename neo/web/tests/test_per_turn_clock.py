"""The clock is per-TURN, the system prompt is per-SESSION.

Regression cover for the stale-clock defect: CLAUDE.md is
written once at session creation and then serves every turn of that
session's life, so a timestamp composed into it froze at creation and
drifted with the session's age — while that block tells the model it is the
authoritative "now" for every date it computes. The fix keeps the long-lived
prefix byte-identical (cache-stable) and ships the clock as a per-turn note
behind it.

These assert BEHAVIOR — what reaches CLAUDE.md and what reaches the model on
each turn — not the shape of the source, so they survive the E2 moves.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT), str(Path(__file__).parent)):
    if p not in sys.path:
        sys.path.insert(0, p)

import neo.web.neo_session as es  # noqa: E402

# Shared fakes live with the session tests — one FakeClient, not two that
# drift apart. Fixtures are NOT importable, so session_env is redefined below.
from test_neo_session import (  # noqa: E402
    FakeClient,
    FakeStore,
    _assistant,
    _drain,
    _result,
    _task,
)


@pytest.fixture()
def session_env(monkeypatch, tmp_path):
    """Flag on + workspaces under tmp_path (never touch the live dirs)."""
    monkeypatch.setenv("ECHO_SESSION_WORKER", "1")
    monkeypatch.setattr(
        es, "_workspace_for",
        lambda task: tmp_path / f"task-{task['task_number']}",
    )
    return tmp_path


# --------------------------------------------------------------------------- #
# The composer: the clock is separable from the rest of the prompt            #
# --------------------------------------------------------------------------- #

def _time_marker(block: str) -> str:
    """The sentence the model is told to anchor every relative date on."""
    return "RIGHT NOW it is"


def test_include_time_false_drops_only_the_clock():
    from neo.core import shared_prompts as sp

    with_clock = sp.build_web_prompt(user="alex")
    without = sp.build_web_prompt(user="alex", include_time=False)

    # The clock is gone...
    assert _time_marker(with_clock) in with_clock
    assert _time_marker(without) not in without
    # ...and nothing else moved: the clockless prompt is exactly the full one
    # with its leading time block removed. A prefix that drifts for any OTHER
    # reason would break the cache this change exists to protect.
    assert with_clock.endswith(without)
    assert with_clock[: -len(without)] == sp.current_time_block(user="alex")


def test_clockless_prompt_is_stable_across_time():
    """Two builds a simulated hour apart are byte-identical."""
    from neo.core import shared_prompts as sp

    real_now = dt.datetime.now

    first = sp.build_web_prompt(user="alex", include_time=False)
    second = sp.build_web_prompt(user="alex", include_time=False)
    assert first == second
    # And the WITH-clock build is NOT stable — it is the thing that must not
    # sit in a long-lived prefix.
    a = sp.current_time_block(user="alex", now=real_now() - dt.timedelta(hours=3))
    b = sp.current_time_block(user="alex", now=real_now())
    assert a != b


# --------------------------------------------------------------------------- #
# The session layer: CLAUDE.md gets no clock, every turn does                 #
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_claude_md_holds_the_prompt_and_each_turn_carries_the_clock(
    session_env,
):
    fake = FakeClient([
        [_assistant("cold answer"), _result("cold answer")],
        [_assistant("warm answer"), _result("warm answer")],
    ])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()

    cold_note = es.TIME_NOTE_HEADER + "RIGHT NOW it is 9:00 AM"
    await mgr.submit_turn(
        store, _task(1), "first ask", "SYSTEM PROMPT, NO CLOCK",
        context_prompt="CTX", time_note=cold_note,
    )
    await _drain(mgr, 1)

    # CLAUDE.md carries the session prompt and NOT the clock.
    md = (session_env / "task-1" / "CLAUDE.md").read_text()
    assert "SYSTEM PROMPT, NO CLOCK" in md
    assert "RIGHT NOW it is" not in md

    # The cold turn still gets a clock — it rides with the turn text.
    # The note is CLOSED before the turn text, never glued to it.
    assert fake.queries[0] == cold_note + es.TIME_NOTE_END + "CTX"

    # An hour later, same warm session: a FRESH clock, same prefix.
    warm_note = es.TIME_NOTE_HEADER + "RIGHT NOW it is 10:00 AM"
    await mgr.submit_turn(
        store, _task(1), "second ask", "SYSTEM PROMPT, NO CLOCK",
        context_prompt="CTX", time_note=warm_note,
    )
    await _drain(mgr, 1)

    assert len(mgr.sessions) == 1, "must have stayed warm"
    assert fake.queries[1] == (
        warm_note + es.TIME_NOTE_END
        + es.warm_header("second ask", mgr.sessions[1].requester) + "second ask"
    )
    # The frozen 9:00 AM stamp is not what the second turn was told.
    assert "10:00 AM" in fake.queries[1]
    assert "9:00 AM" not in fake.queries[1]
    # CLAUDE.md was never rewritten mid-session, which is exactly why the
    # clock cannot live there.
    assert (session_env / "task-1" / "CLAUDE.md").read_text() == md


@pytest.mark.asyncio
async def test_no_time_note_keeps_the_turn_text_untouched(session_env):
    """Callers that pass no note (every non-session caller) are unchanged."""
    fake = FakeClient([[_assistant("ok"), _result("ok")]])
    mgr = es.SessionManager(client_factory=lambda o: fake)

    await mgr.submit_turn(
        FakeStore(), _task(2), "ask", "SYS", context_prompt="CTX",
    )
    await _drain(mgr, 2)
    assert fake.queries[0] == "CTX"


# --------------------------------------------------------------------------- #
# The prompt is built on the COLD path only                                   #
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_system_prompt_builder_runs_once_per_session(session_env):
    """A warm turn used to compose ~100KB of prompt and discard it."""
    fake = FakeClient([
        [_assistant("a"), _result("a")],
        [_assistant("b"), _result("b")],
    ])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    calls: list[int] = []

    def build() -> str:
        calls.append(1)
        return "LAZY SYSTEM PROMPT"

    for msg in ("first", "second"):
        await mgr.submit_turn(
            store, _task(3), msg, build, context_prompt="CTX",
        )
        await _drain(mgr, 3)

    assert len(calls) == 1, f"builder ran {len(calls)}x for one session"
    assert "LAZY SYSTEM PROMPT" in (session_env / "task-3" / "CLAUDE.md").read_text()


@pytest.mark.asyncio
async def test_builder_failure_does_not_kill_the_session(session_env):
    """Same fail-open contract as every other helper on this path."""
    fake = FakeClient([[_assistant("ok"), _result("ok")]])
    mgr = es.SessionManager(client_factory=lambda o: fake)

    def boom() -> str:
        raise RuntimeError("skills table is on fire")

    await mgr.submit_turn(
        FakeStore(), _task(4), "ask", boom, context_prompt="CTX",
    )
    await _drain(mgr, 4)
    assert 4 in mgr.sessions
    assert not (session_env / "task-4" / "CLAUDE.md").exists()


# --------------------------------------------------------------------------- #
# The worker wires both halves together                                       #
# --------------------------------------------------------------------------- #

def test_build_turn_emits_a_clockless_prompt_and_a_live_note(
    tmp_path, monkeypatch,
):
    from neo.core import shared_prompts as sp
    from neo.web import session_worker as sw
    from test_session_worker import FakeManager, FakeStore as WorkerStore

    store = WorkerStore({99: {"task_number": 99, "status": "pending"}})
    worker = sw.SessionWorker(
        store=store, manager=FakeManager(), sock_path=str(tmp_path / "x.sock"),
    )
    monkeypatch.setattr(
        worker._es, "_workspace_for", lambda task: tmp_path / "ws",
        raising=False,
    )

    built = worker._build_turn(
        {"task_number": 99, "owner_email": "alex@example.com"}, "hi",
    )

    note = built["time_note"]
    assert note and "RIGHT NOW it is" in note
    assert note.startswith(es.TIME_NOTE_HEADER)

    prompt = built["system_prompt"]
    assert callable(prompt), "prompt must be lazy so warm turns skip the build"
    composed = prompt()
    assert composed, "the cold path still needs a real prompt"
    assert "RIGHT NOW it is" not in composed
    assert composed == sp.build_web_prompt(user="alex", include_time=False)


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
