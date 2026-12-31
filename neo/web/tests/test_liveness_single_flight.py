"""Problem B: concurrent identical job-liveness polls must share one walk."""
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))
from neo.web.routes import api  # noqa: E402

SRC = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
assert os.path.realpath(api.__file__).startswith(SRC), "imported a different neo tree"


# ---- single flight -------------------------------------------------------
def test_concurrent_identical_liveness_requests_compute_once():
    api._liveness_cache.clear()
    calls = []
    gate = threading.Event()

    def compute():
        calls.append(1)
        gate.wait(5)  # the walk is "slow": everyone else arrives meanwhile
        return {"state": "running"}

    out, errs = [], []

    def req():
        try:
            out.append(api._liveness_single_flight(("t", "j", ()), compute))
        except Exception as e:  # noqa: BLE001
            errs.append(e)

    ts = [threading.Thread(target=req) for _ in range(12)]
    [t.start() for t in ts]
    time.sleep(0.3)
    gate.set()
    [t.join(10) for t in ts]
    assert not errs
    assert len(calls) == 1
    assert out == [{"state": "running"}] * 12


def test_leader_failure_is_not_shared_and_clears_the_flight():
    api._liveness_cache.clear()

    def boom():
        raise ValueError("refused")

    for _ in range(2):  # a second call must not hang on a stale flight
        try:
            api._liveness_single_flight(("t", "bad", ()), boom)
        except ValueError:
            pass
        else:
            raise AssertionError("error swallowed")
    assert ("t", "bad", ()) not in api._liveness_inflight


def test_result_is_cached_for_the_ttl_after_the_flight():
    api._liveness_cache.clear()
    n = []
    key = ("t", "c", ())
    api._liveness_single_flight(key, lambda: n.append(1) or {"a": 1})
    assert api._liveness_cache_get(key) == {"a": 1}


def test_different_keys_do_not_wait_on_each_other():
    api._liveness_cache.clear()
    gate = threading.Event()
    started = threading.Event()

    def slow():
        started.set()
        gate.wait(5)
        return {"k": "slow"}

    t = threading.Thread(target=lambda: api._liveness_single_flight(("a",), slow))
    t.start()
    assert started.wait(2)
    t0 = time.monotonic()
    assert api._liveness_single_flight(("b",), lambda: {"k": "fast"}) == {"k": "fast"}
    assert time.monotonic() - t0 < 1
    gate.set()
    t.join(5)
