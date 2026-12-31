"""Full-thread loads are capped at 2 in flight.

A tail-less GET /api/tasks/{n} projects the whole thread (1.8-3.9 s of CPU on
a big one). The tab bar's prefetch fired one per open tab at once and the GIL
made every other handler crawl. The route now runs the full path under a
CapacityLimiter(2); tail opens are not capped.

The harness dispatches the endpoint the way Starlette does (a sync handler
goes to a worker thread, an async one is awaited), so on the old sync route
all six loads run at once and the cap test fails.
"""
from __future__ import annotations

import inspect
import json
import sys
import threading
import time
from pathlib import Path

import anyio
import pytest

_REPO = Path(__file__).resolve().parents[3]
for _p in (str(_REPO),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

TASK = 91
VIEWER = "alex@example.org"


class _Req:
    def __init__(self, params=None):
        self.query_params = params or {}
        self.session = {"user": {"email": VIEWER}}
        self.headers = {}


@pytest.fixture()
def api(tmp_path, monkeypatch):
    for k in ("NEO_TURN_TOKEN", "ECHO_TURN_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    from neo.core.storage import Store
    from neo.web.routes import api as api_mod
    s = Store(tmp_path / "cap.db")
    for i in range(80):
        s.append_vulcan_message(task_number=TASK, author="user" if i % 2 else "echo",
                                source="web", kind="message", body=f"line {i}",
                                now=1_000_000 + i)
    task = {"task_number": TASK, "owner_email": VIEWER, "status": "done",
            "user_message": "hi", "started_at": 1, "last_active_at": 2}
    monkeypatch.setattr(s, "get_task", lambda n, **k: dict(task), raising=False)
    monkeypatch.setattr(api_mod, "_user_from_session", lambda r: {"email": VIEWER})
    monkeypatch.setattr(api_mod, "_scoped_store", lambda r: s)
    monkeypatch.setattr(api_mod, "_can_access", lambda t, r: True)

    # Make every row read slow and count how many run at the same time. Both
    # the full read and the bounded tail read go through here.
    state = {"now": 0, "peak_full": 0, "peak_tail": 0}
    lock = threading.Lock()

    def slow(kind, real):
        def wrapped(*a, **kw):
            with lock:
                state["now"] += 1
                key = "peak_" + kind
                state[key] = max(state[key], state["now"])
            try:
                time.sleep(0.15)
                return real(*a, **kw)
            finally:
                with lock:
                    state["now"] -= 1
        return wrapped

    monkeypatch.setattr(s, "list_vulcan_messages",
                        slow("full", s.list_vulcan_messages), raising=False)
    monkeypatch.setattr(s, "list_vulcan_messages_tail",
                        slow("tail", s.list_vulcan_messages_tail), raising=False)
    api_mod._test_state = state
    yield api_mod
    del api_mod._test_state


async def _dispatch(api_mod, params):
    """Call the endpoint the way Starlette would."""
    fn = api_mod.api_task_detail
    if inspect.iscoroutinefunction(fn):
        resp = await fn(TASK, _Req(params))
    else:
        resp = await anyio.to_thread.run_sync(fn, TASK, _Req(params))
    return json.loads(resp.body)


def _fire(api_mod, n, params):
    out = []

    async def main():
        async with anyio.create_task_group() as tg:
            for _ in range(n):
                async def one():
                    out.append(await _dispatch(api_mod, params))
                tg.start_soon(one)
    anyio.run(main)
    return out


def test_at_most_two_full_loads_run_at_once(api):
    out = _fire(api, 6, None)
    assert len(out) == 6
    assert all(len(r["messages"]) == 80 for r in out)  # still the WHOLE thread
    assert all(r["has_more_before"] is False for r in out)
    assert api._test_state["peak_full"] == 2, api._test_state


def test_tail_opens_are_not_capped(api):
    out = _fire(api, 4, {"tail": "10"})
    assert all(len(r["messages"]) == 10 and r["has_more_before"] for r in out)
    assert api._test_state["peak_tail"] >= 3, api._test_state
    assert api._test_state["peak_full"] == 0


def test_missing_tail_still_means_full_thread(api):
    # Other callers rely on the full load; only concurrency is capped.
    out = _fire(api, 1, {"tail": "0"})
    assert len(out[0]["messages"]) == 80


def test_limiter_is_two():
    from neo.web.routes import api as api_mod
    assert api_mod._FULL_DETAIL_LIMITER.total_tokens == 2
