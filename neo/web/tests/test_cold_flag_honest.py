"""The cold flag in turn_timings must mean what it says: session CREATED
this turn — not "a context prompt was built", which the worker does every
turn in case the session is gone, so that guess is a constant True (44/44
prod rows cold=1, provably wrong against live warm sessions).

Two seams, each pinned so a dropped wire fails exactly one test:
  * neo_session fires on_cold with the observed truth (created vs reused);
  * session_worker records cold_seen[-1] when the callback fired, and only
    falls back to the old context-built guess when it never did (legacy
    neo_session without the callback).
"""
from __future__ import annotations

import sys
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


# --------------------------------------------------------------------------- #
# session_worker: what actually lands in turn_timings                          #
# --------------------------------------------------------------------------- #

class _TimingStore(WorkerFakeStore):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.timings: list[dict] = []

    def log_turn_timing(self, tn, **kw):
        self.timings.append({"task": tn, **kw})


def _delivered_cold(tmp_path, monkeypatch, *, cold, cold_seen):
    store = _TimingStore({5: {"task_number": 5, "status": "pending"}})
    worker = sw.SessionWorker(
        store=store, manager=FakeManager(), sock_path=str(tmp_path / "x.sock")
    )
    import neo.web.routes.tasks as tasks_mod

    monkeypatch.setattr(
        tasks_mod, "_deliver_neo_reply", lambda *a, **kw: True, raising=False
    )
    cb = worker._make_deliver(
        {"task_number": 5}, status_refs={}, group_kinds=set(),
        turn_started_at=1, hb_path=tmp_path / sw.HEARTBEAT_NAME,
        attach_snapshot={}, attachment_backstop=False,
        cold=cold, cold_seen=cold_seen,
    )
    cb("done")
    assert len(store.timings) == 1
    return store.timings[0]["cold"]


def test_warm_turn_logs_cold_false_even_though_a_context_was_built(
        tmp_path, monkeypatch):
    # The worker's guess says cold (context built — it always is); the
    # session said warm. The session's word wins.
    assert _delivered_cold(tmp_path, monkeypatch,
                           cold=True, cold_seen=[False]) is False


def test_no_callback_falls_back_to_the_old_guess(tmp_path, monkeypatch):
    # Legacy neo_session that never fires on_cold: an empty list must not
    # be read as "warm" — fall back to the context-built guess.
    assert _delivered_cold(tmp_path, monkeypatch,
                           cold=True, cold_seen=[]) is True


def test_seat_failover_rerun_last_value_wins(tmp_path, monkeypatch):
    # First attempt warm, seat failover re-ran cold: the turn the user got
    # was the cold one.
    assert _delivered_cold(tmp_path, monkeypatch,
                           cold=False, cold_seen=[False, True]) is True


def test_build_turn_wires_on_cold_through_to_the_timing_row(
        tmp_path, monkeypatch):
    """End to end through _build_turn's own closures: the on_cold the build
    hands out must feed the SAME list the deliverer reads."""
    store = _TimingStore({11: {"task_number": 11, "status": "pending"}})
    worker = sw.SessionWorker(
        store=store, manager=FakeManager(), sock_path=str(tmp_path / "x.sock")
    )
    monkeypatch.setattr(
        worker._es, "_workspace_for", lambda task: tmp_path / "ws", raising=False
    )
    import neo.web.routes.tasks as tasks_mod

    monkeypatch.setattr(
        tasks_mod, "_deliver_neo_reply", lambda *a, **kw: True, raising=False
    )
    built = worker._build_turn({"task_number": 11, "owner_email": "n@x.com"}, "hi")
    assert callable(built.get("on_cold"))
    built["on_cold"](False)
    built["deliver"]("the reply")
    assert store.timings[-1]["cold"] is False


# --------------------------------------------------------------------------- #
# neo_session: on_cold carries the observed truth                             #
# --------------------------------------------------------------------------- #

@pytest.fixture()
def session_env(monkeypatch, tmp_path):
    monkeypatch.setenv("ECHO_SESSION_WORKER", "1")
    monkeypatch.setattr(
        es, "_workspace_for",
        lambda task: tmp_path / f"task-{task['task_number']}",
    )
    return tmp_path


@pytest.mark.asyncio
async def test_session_reports_cold_then_warm(session_env):
    fake = FakeClient(auto_replies=[
        [_assistant("a"), _result("first")],
        [_assistant("b"), _result("second")],
    ])
    mgr = es.SessionManager(
        client_factory=lambda o: fake, progress_interval=float("inf"),
    )
    store, seen = FakeStore(), []
    await mgr.submit_turn(
        store, _task(41), "hi", "SYS", context_prompt="CTX",
        on_cold=seen.append, on_turn_complete=lambda t: None,
    )
    await _drain(mgr, 41)
    assert seen == [True], "first turn creates the session — that IS cold"

    await mgr.submit_turn(
        store, _task(41), "again", "SYS", context_prompt="CTX",
        on_cold=seen.append, on_turn_complete=lambda t: None,
    )
    await _drain(mgr, 41)
    assert seen == [True, False], "second turn reused the session — warm"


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
