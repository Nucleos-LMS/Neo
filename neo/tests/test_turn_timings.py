"""Per-turn latency, cold vs warm, as a number (Goal 2).

Mutation checks: drop the cold/warm split in turn_latency_summary and the
second test's cold p50 equals the warm one; drop the log_turn_timing call
from the worker's delivery and the wiring test fails.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path


from neo.core.storage import Store  # noqa: E402


def _store() -> Store:
    return Store(Path(tempfile.mktemp(suffix=".db")))


def test_empty_summary_has_shape_but_no_numbers():
    s = _store().turn_latency_summary()
    assert s == {"n": 0, "warm": {"n": 0, "p50_s": None, "p95_s": None},
                 "cold": {"n": 0, "p50_s": None, "p95_s": None},
                 "cold_context_p50_ms": None,
                 "cold_context": {"hits": 0, "misses": 0, "hit_p50_ms": None, "miss_p50_ms": None},
                 "first_visible": {"n": 0, "p50_ms": None, "p90_ms": None},
                 "by_engine": {}}


def test_cold_and_warm_are_summarised_separately():
    st = _store()
    for i, secs in enumerate([4, 6, 5, 90]):  # warm: three quick ones and an outlier
        st.log_turn_timing(1, started_at=1000 + i * 100, delivered_at=1000 + i * 100 + secs,
                           cold=False, partials=i)
    for i, (secs, ctx) in enumerate([(50, 17000), (60, 15000)]):
        st.log_turn_timing(2, started_at=5000 + i * 100, delivered_at=5000 + i * 100 + secs,
                           cold=True, context_ms=ctx)
    s = st.turn_latency_summary()
    assert s["n"] == 6
    assert s["warm"] == {"n": 4, "p50_s": 6, "p95_s": 90}
    assert s["cold"]["n"] == 2 and s["cold"]["p50_s"] in (50, 60)
    assert s["cold_context_p50_ms"] in (15000, 17000)


def test_the_window_is_the_most_recent_turns():
    st = _store()
    for i in range(10):
        st.log_turn_timing(3, started_at=i, delivered_at=i + (1 if i < 5 else 100), cold=False)
    s = st.turn_latency_summary(limit=5)
    assert s["n"] == 5 and s["warm"]["p50_s"] == 100


def test_the_worker_records_a_timing_at_delivery_and_knows_cold_from_warm():
    src = (Path(__file__).resolve().parents[2] / "neo" / "web" / "session_worker.py").read_text()
    assert "self.store.log_turn_timing(" in src
    assert "cold=context_prompt is not None" in src, "cold = a context was rebuilt this turn"
    assert "context_ms = int((time.monotonic() - _ctx_t0) * 1000)" in src
