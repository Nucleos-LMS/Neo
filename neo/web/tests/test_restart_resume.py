"""A restart never loses a turn.

The worker records every accepted turn in ``inflight_turns`` until its reply
is delivered; on SIGTERM it stops taking turns and waits (bounded) for the
streaming ones; whatever is still in flight when a worker STARTS is
re-dispatched by itself, a bounded number of times. Twelve
turns in one day ended with "say continue" after promotion restarts and a
reboot (Alex: "a real in-work thread should have restarted after the
reboots and kept going without user intervention").

Mutation checks: drop the _mark_inflight call and the first test fails;
drop the clear in _clearing and the second fails; drop the attempts cap and
the fourth fails; drop the drain loop and the fifth fails.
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
sys.path.insert(0, str(ROOT))

from neo.core.storage import Store  # noqa: E402
import neo.web.session_worker as sw  # noqa: E402


def _store() -> tuple[Store, int]:
    st = Store(Path(tempfile.mktemp(suffix=".db")))
    tn, _ = st.get_or_create_task(
        thread_ts="web-x", session_uuid="u1", conversation_id=None,
        local_task_id="web-x", user_message="New conversation", now=1000,
        task_kind="dm_claude",
    )
    assert st.get_task(tn), "fixture task row"
    return st, tn


class Manager:
    def __init__(self):
        self.sessions: dict[int, SimpleNamespace] = {}
        self.calls: list[dict] = []
        self.closed = False

    async def try_steer(self, task, prompt, *, requester_email=None):
        return False

    async def submit_turn(self, store, task, prompt, system_prompt, **kw):
        self.calls.append({"task_number": task["task_number"], "prompt": prompt, **kw})

    async def close_all(self, *, reason=""):
        self.closed = True


async def _resume(w):
    """resume_inflight schedules the turns; run them to completion too."""
    out = await w.resume_inflight()
    await asyncio.gather(*list(w._turn_tasks))
    return out


def _worker(store, manager, tmp_path):
    w = sw.SessionWorker(store=store, manager=manager, sock_path=str(tmp_path / "w.sock"))
    w._build_turn = lambda task, prompt: {  # type: ignore[method-assign]
        "system_prompt": "SYS", "context_prompt": "CTX", "deliver": lambda *a, **k: None,
    }
    w._requester_of = lambda task: "alex@example.com"  # type: ignore[method-assign]
    return w


def test_an_accepted_turn_is_in_flight_until_its_reply_is_delivered(tmp_path):
    st, tn = _store(); m = Manager(); w = _worker(st, m, tmp_path)
    asyncio.run(w._run_turn(st.get_task(tn), "find everyone"))
    rows = st.list_inflight_turns()
    assert [r["task_number"] for r in rows] == [tn]
    assert rows[0]["prompt"] == "find everyone" and rows[0]["requester"] == "alex@example.com"
    # the deliver callback the manager got clears the row when it fires
    m.calls[0]["on_turn_complete"]("reply text")
    assert st.list_inflight_turns() == []


def test_a_steer_adds_to_the_in_flight_prompt_rather_than_replacing_it():
    st, tn = _store()
    st.mark_turn_inflight(tn, "first ask", requester="alex@example.com")
    st.mark_turn_inflight(tn, "also do this", requester=None)
    row = st.list_inflight_turns()[0]
    assert row["prompt"] == "first ask\n\nalso do this" and row["requester"] == "alex@example.com"
    st.mark_turn_inflight(tn, "also do this")  # a duplicate does not pile up
    assert st.list_inflight_turns()[0]["prompt"].count("also do this") == 1


def test_the_next_worker_resumes_what_was_in_flight(tmp_path):
    st, tn = _store(); st.mark_turn_inflight(tn, "find everyone", requester="alex@example.com")
    m = Manager(); w = _worker(st, m, tmp_path)
    resumed = asyncio.run(_resume(w))
    assert resumed == [tn]
    assert len(m.calls) == 1
    sent = m.calls[0]["prompt"]
    assert sent.startswith(sw.RESUME_PREFIX) and sent.endswith("find everyone")
    assert "do not repeat" in sent
    # still in flight (the resumed turn has not delivered), attempts counted
    assert st.list_inflight_turns()[0]["attempts"] == 1


def test_a_turn_that_keeps_dying_with_the_worker_is_dropped_not_looped(tmp_path):
    st, tn = _store(); st.mark_turn_inflight(tn, "x")
    m = Manager(); w = _worker(st, m, tmp_path)
    assert asyncio.run(_resume(w)) == [tn]
    assert asyncio.run(_resume(w)) == [tn]
    assert asyncio.run(_resume(w)) == []      # third worker start: give up
    assert st.list_inflight_turns() == [] and len(m.calls) == 2


def test_an_old_row_is_not_resumed():
    st, tn = _store(); st.mark_turn_inflight(tn, "x", now=int(time.time()) - 7 * 3600)
    assert st.list_inflight_turns() == []
    assert st.list_inflight_turns(max_age_secs=8 * 3600)


def test_drain_waits_for_streaming_turns_then_holds_new_ones(tmp_path):
    st, tn = _store(); m = Manager(); w = _worker(st, m, tmp_path)
    m.sessions[tn] = SimpleNamespace(state="streaming")

    async def scenario():
        async def finish_later():
            await asyncio.sleep(0.7)
            m.sessions[tn].state = "idle"
        asyncio.get_running_loop().create_task(finish_later())
        t0 = time.monotonic()
        left = await w.drain(timeout=5)
        return left, time.monotonic() - t0

    left, took = asyncio.run(scenario())
    assert left == [] and 0.6 < took < 3
    # once draining, a new turn is HELD for the next worker (never run here,
    # never refused into the composer's concurrent fallback) — see
    # test_mid_turn_steering for the hold's contract.
    resp = asyncio.run(w.handle_request({"op": "turn", "task_number": tn, "prompt": "late"}))
    assert resp == {"ok": True, "accepted": True, "held": True}
    assert m.calls == [] and [r["prompt"] for r in st.list_inflight_turns()] == ["late"]


def test_drain_gives_up_after_the_window_and_leaves_the_row_for_the_next_worker(tmp_path):
    st, tn = _store(); m = Manager(); w = _worker(st, m, tmp_path)
    st.mark_turn_inflight(tn, "slow one")
    m.sessions[tn] = SimpleNamespace(state="streaming")
    left = asyncio.run(w.drain(timeout=0.6))
    assert left == [tn]
    assert [r["task_number"] for r in st.list_inflight_turns()] == [tn]


def test_the_close_time_note_no_longer_asks_for_continue():
    """The RESTART note. (The mid-turn *error* note still asks — an errored
    turn is not re-dispatched, a restarted one is.)"""
    src = (ROOT / "neo" / "web" / "neo_session.py").read_text()
    assert "The session ended mid-turn" not in src
    assert "Interrupted by a service restart" in src and "resuming " in src


def test_store_methods_are_classified_tenant_neutral():
    from neo.core import storage
    for name in ("mark_turn_inflight", "clear_turn_inflight", "bump_turn_inflight", "list_inflight_turns"):
        assert name in storage.ScopedStore.SCOPE_SAFE, name
