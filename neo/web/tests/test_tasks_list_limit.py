"""GET /api/tasks honours ?limit=N (user sweep, item 26).

The param used to be ignored: limit=2 returned every task, so a widget asking
for a handful paid for the whole ~300KB list. Absent/invalid limit keeps the
full list."""
from __future__ import annotations

import time

import pytest

from neo.web.routes import api as api_mod

from .test_api_chat import (  # noqa: F401  (fixtures)
    app,
    client,
    store,
    vulcan_env,
    _login,
)


@pytest.fixture(autouse=True)
def _fresh_flight_cache():
    # The list's single-flight cache is module-global; another test's body
    # must not answer this one's request.
    api_mod._TASKS_FLIGHT.clear()
    yield
    api_mod._TASKS_FLIGHT.clear()


def _seed(store, n: int) -> list[int]:
    out = []
    base = int(time.time())
    for i in range(n):
        number, _ = store.get_or_create_task(
            thread_ts=f"thr-limit-{i}", session_uuid=f"s-{i}",
            conversation_id=f"c-{i}", local_task_id=str(i),
            user_message=f"task {i}", now=base + i,
        )
        out.append(number)
    return out


def _numbers(r):
    assert r.status_code == 200, r.text
    return [t["task_number"] for t in r.json()["tasks"]]


def test_limit_caps_the_list(client, app, store):
    _login(client, app)
    _seed(store, 5)
    full = _numbers(client.get("/api/tasks"))
    assert len(full) == 5
    two = _numbers(client.get("/api/tasks?limit=2"))
    assert two == full[:2]


def test_limit_is_part_of_the_cache_key(client, app, store):
    _login(client, app)
    _seed(store, 4)
    assert len(_numbers(client.get("/api/tasks?limit=1"))) == 1
    # an immediately-following unlimited call must not be served the 1-row body
    assert len(_numbers(client.get("/api/tasks"))) == 4


def test_bad_limit_means_full_list(client, app, store):
    _login(client, app)
    _seed(store, 3)
    for q in ("limit=abc", "limit=0", "limit=-4", "limit="):
        assert len(_numbers(client.get(f"/api/tasks?{q}"))) == 3, q
