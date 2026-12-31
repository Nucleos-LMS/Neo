"""/api/logo misses: one fetch per domain, never on the shared executor.

The regression pinned here: GET /api/logo/acme.example took over 8 s. A miss is negative-cached only after search() finishes (8 s+ for a slow
site); until then every request started its own search via asyncio.to_thread,
and a timed-out wait left the thread running. N expired misses on one Home
load parked N shared default-executor workers.
"""
import asyncio
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import pytest  # noqa: E402
from neo.web import org_logos  # noqa: E402


class _Store:
    db_path = "logo-single-flight-test"

    def __init__(self):
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.lock = threading.Lock()

    @contextmanager
    def _conn(self):
        with self.lock:
            yield self.db
            self.db.commit()


@pytest.fixture
def slow_search(monkeypatch):
    calls = []
    release = threading.Event()

    def fake_search(domain):
        calls.append(domain)
        release.wait(5)
        return None, None, [("site", "no image")]

    monkeypatch.setattr(org_logos, "search", fake_search)
    org_logos._TABLE_READY.discard(_Store.db_path)
    yield calls, release
    release.set()


def test_concurrent_misses_share_one_fetch(slow_search):
    calls, release = slow_search
    store = _Store()
    futs = [org_logos.fetch_single_flight(store, "slow.example.gov") for _ in range(5)]
    time.sleep(0.2)
    assert len(calls) == 1
    assert len({id(f) for f in futs}) == 1
    release.set()
    assert futs[0].result(5) is None
    # the miss is now negative-cached: a later fetch does not search again
    org_logos.fetch_single_flight(store, "slow.example.gov").result(5)
    assert len(calls) == 1


def _route():
    from neo.web.routes import api
    return api.api_logo


class _Req:
    def __init__(self, store):
        self.app = type("A", (), {})()
        self.app.state = type("S", (), {"store": store})()


def test_route_never_uses_default_executor_and_joins_inflight(slow_search, monkeypatch):
    calls, release = slow_search
    store = _Store()
    api_logo = _route()

    def boom(*a, **k):
        raise AssertionError("logo fetch on the shared default executor")

    monkeypatch.setattr(asyncio, "to_thread", boom)

    async def go():
        loop = asyncio.get_running_loop()
        used = []
        orig = loop.run_in_executor

        def spy(ex, *a):
            used.append(ex)
            return orig(ex, *a)
        loop.run_in_executor = spy
        t0 = time.monotonic()
        rs = await asyncio.gather(*[
            _req_with_timeout(api_logo, store) for _ in range(4)])
        return rs, used, time.monotonic() - t0

    async def _req_with_timeout(fn, s):
        return await fn("slow.example.gov", _Req(s))

    # shrink the route's 8 s wait so the test is quick
    real_wait_for = asyncio.wait_for

    async def short_wait_for(aw, timeout):
        return await real_wait_for(aw, timeout=min(timeout, 0.5))
    monkeypatch.setattr(asyncio, "wait_for", short_wait_for)

    # One busy worker, so the requested domain's fetch is QUEUED while the
    # waiters time out: a queued future is the one a bare cancel would kill.
    from concurrent.futures import ThreadPoolExecutor
    pool = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(org_logos, "_FETCH_POOL", pool)
    org_logos.fetch_single_flight(store, "blocker.example.gov")
    time.sleep(0.1)

    rs, used, dt = asyncio.run(go())
    assert [r.status_code for r in rs] == [404] * 4
    assert None not in used
    # a waiter timing out must not cancel the shared fetch
    fut = org_logos._INFLIGHT.get("slow.example.gov")
    assert fut is not None and not fut.cancelled(), "timeout cancelled the shared fetch"
    release.set()
    fut.result(5)
    assert calls.count("slow.example.gov") == 1, "concurrent requests stacked fetches"
    pool.shutdown(wait=True)
