"""Cold-start context: the summary refresh leaves the critical path.

Measured on prod (turn_timings): a cold turn's context build was
12–15 s whenever the rolling summary's Haiku refresh ran inline and
90–400 ms otherwise, for the same threads. With a
``defer`` hook the cached summary is served at once and the refresh runs in
the background; the turn loses nothing because the messages the refresh
would fold in are appended verbatim after the cached summary (they are NOT in
the recent window — that was the old assumption, wrong, audit).

Mutation checks: drop the ``defer`` branch and the first test fails; drop
the in-flight set and the dedupe test fails; drop the "no cache → inline"
rule and the third fails; drop the flag write in log_turn_timing and the
ledger test fails.
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.core import thread_context as tc  # noqa: E402
from neo.core.storage import Store  # noqa: E402
import neo.web.session_worker as sw  # noqa: E402


class _Store:
    def __init__(self):
        self.rows: dict[str, dict] = {}

    def get_thread_summary(self, key):
        return self.rows.get(key)

    def set_thread_summary(self, key, summary, upto, at):
        self.rows[key] = {"summary": summary, "upto_count": upto, "updated_at": at}


def _msgs(n):
    return [{"author": "Alex" if i % 2 else "Echo", "text": f"m{i}"} for i in range(n)]


@pytest.fixture(autouse=True)
def _clean():
    tc._REFRESH_INFLIGHT.clear()
    yield
    tc._REFRESH_INFLIGHT.clear()


def test_a_due_refresh_is_deferred_and_the_cached_summary_served(monkeypatch):
    st = _Store()
    st.set_thread_summary("web:1", "SUMMARY v1", 24, 0)
    calls: list = []
    monkeypatch.setattr(tc, "summarize_older", lambda older, **k: calls.append(len(older)) or "SUMMARY v2")
    scheduled: list = []
    stats: dict = {}
    # 44 messages, recent 16 → 28 older; watermark 24 → 4 new: not due.
    # The 4 turns past the watermark ride along verbatim (they are outside the
    # recent window too — audit).
    out = tc.rolling_summary(st, "web:1", _msgs(44), recent_n=16, refresh_every=8,
                             defer=scheduled.append, stats=stats)
    assert out.startswith("SUMMARY v1") and "m24" in out and "m27" in out
    assert stats["summary"] == "cached" and not scheduled and not calls
    # 52 messages → 36 older; 12 past the watermark: due. Served from cache, refresh scheduled.
    out = tc.rolling_summary(st, "web:1", _msgs(52), recent_n=16, refresh_every=8,
                             defer=lambda fn: scheduled.append(fn) or True, stats=stats)
    assert out.startswith("SUMMARY v1") and stats["summary"] == "deferred"
    assert "m24" in out and "m35" in out, "served from cache, the uncovered turns verbatim"
    assert len(scheduled) == 1 and calls == [], "the Haiku call must not run in front of the turn"
    scheduled[0]()  # the background refresh
    assert calls == [12], "incremental: only the delta past the watermark is summarised"
    assert st.rows["web:1"]["summary"] == "SUMMARY v2" and st.rows["web:1"]["upto_count"] == 36
    # next cold start: fresh enough, no refresh at all
    assert tc.rolling_summary(st, "web:1", _msgs(52), recent_n=16, refresh_every=8,
                              defer=lambda fn: True, stats=stats) == "SUMMARY v2"
    assert stats["summary"] == "cached"


def test_a_refresh_already_running_is_not_started_twice(monkeypatch):
    st = _Store()
    st.set_thread_summary("web:1", "S1", 8, 0)
    monkeypatch.setattr(tc, "summarize_older", lambda older, **k: "S2")
    held: list = []
    stats: dict = {}
    tc.rolling_summary(st, "web:1", _msgs(40), recent_n=16, refresh_every=8,
                       defer=lambda fn: held.append(fn) or True, stats=stats)
    assert stats["summary"] == "deferred"
    # simulate the refresh being in flight on another thread
    gate = threading.Event()
    monkeypatch.setattr(tc, "summarize_older", lambda older, **k: gate.wait(2) or "S2")
    t = threading.Thread(target=held[0]); t.start()
    for _ in range(50):
        if "web:1" in tc._REFRESH_INFLIGHT:
            break
        threading.Event().wait(0.01)
    second: list = []
    out = tc.rolling_summary(st, "web:1", _msgs(40), recent_n=16, refresh_every=8,
                             defer=lambda fn: second.append(fn) or True, stats=stats)
    assert out.startswith("S1") and stats["summary"] == "inflight" and second == []
    gate.set(); t.join(3)
    assert "web:1" not in tc._REFRESH_INFLIGHT


def test_the_first_summary_of_a_thread_still_builds_inline(monkeypatch):
    """No cache → nothing to serve: build now, even with a scheduler offered."""
    st = _Store()
    monkeypatch.setattr(tc, "summarize_older", lambda older, **k: "FIRST")
    stats: dict = {}
    out = tc.rolling_summary(st, "web:9", _msgs(40), recent_n=16, refresh_every=8,
                             defer=lambda fn: True, stats=stats)
    assert out == "FIRST" and stats["summary"] == "refreshed"
    assert st.rows["web:9"]["upto_count"] == 24


def test_a_broken_scheduler_falls_back_to_inline(monkeypatch):
    st = _Store()
    st.set_thread_summary("web:1", "S1", 8, 0)
    monkeypatch.setattr(tc, "summarize_older", lambda older, **k: "S2")
    stats: dict = {}

    def boom(fn):
        raise RuntimeError("no loop")

    assert tc.rolling_summary(st, "web:1", _msgs(40), recent_n=16, refresh_every=8,
                              defer=boom, stats=stats) == "S2"
    assert stats["summary"] == "refreshed"
    assert tc.rolling_summary(st, "web:1", _msgs(40), recent_n=16, refresh_every=8,
                              defer=lambda fn: False, stats=stats) == "S2"  # declined → inline → no-op
    assert stats["summary"] == "cached"


def test_without_the_hook_behaviour_is_exactly_as_before(monkeypatch):
    st = _Store()
    st.set_thread_summary("web:1", "S1", 8, 0)
    monkeypatch.setattr(tc, "summarize_older", lambda older, **k: "S2")
    assert tc.rolling_summary(st, "web:1", _msgs(40), recent_n=16, refresh_every=8) == "S2"


def test_the_worker_schedules_the_refresh_on_its_loop(tmp_path):
    w = sw.SessionWorker(store=object(), manager=object(), sock_path=str(tmp_path / "x.sock"))
    ran = threading.Event()
    assert w._defer_blocking(ran.set) is False, "no loop yet → the caller runs it inline"

    async def scenario():
        w._loop = asyncio.get_running_loop()
        ok = w._defer_blocking(ran.set)
        await asyncio.sleep(0.2)
        return ok

    assert asyncio.run(scenario()) is True and ran.is_set()


def test_the_timing_ledger_records_whether_the_context_was_cached():
    st = Store(Path(tempfile.mktemp(suffix=".db")))
    st.log_turn_timing(1, started_at=100, delivered_at=160, cold=True, context_ms=15000, context_cache_hit=False)
    st.log_turn_timing(1, started_at=200, delivered_at=250, cold=True, context_ms=300, context_cache_hit=True)
    st.log_turn_timing(1, started_at=300, delivered_at=320, cold=False)
    s = st.turn_latency_summary()
    assert s["cold_context"] == {"hits": 1, "misses": 1, "hit_p50_ms": 300, "miss_p50_ms": 15000}
    assert s["cold_context_p50_ms"] in (300, 15000)
