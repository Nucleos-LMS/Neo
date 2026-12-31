"""The draft-thread trail survives a restart: a COLD in-memory cache serves
the last good trail persisted on disk WITHOUT calling Graph on the request
path, and refreshes it from Graph in the background.

GET /api/tasks/{n}/drafts/{id}/thread took
3.1 s right after a restart, because the trail cache was memory only and the
first mount after the restart waited on Microsoft Graph.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

import neo.web.routes.api as api  # noqa: E402
from neo.domain import provider_breaker  # noqa: E402

OWNER = "owner@example.org"
SHAREE = "sharee@example.org"
CONV = "AAQkConvPersist"


def _payload(tag):
    return {"messages": [{"id": f"m-{tag}", "from": {"email": "buyer@example.org"},
                          "body": f"trail {tag}", "attachments": []}],
            "errors": {}}


class Store:
    def __init__(self, meta):
        self.meta = meta

    def get_task(self, task_number, **kw):
        return {"task_number": task_number, "owner_email": OWNER}

    def get_vulcan_draft(self, task_number, draft_id):
        return {"draft_id": draft_id, "draft_meta_json": json.dumps(self.meta)}


class Req:
    def __init__(self, scope):
        self.scope = scope


def _restart():
    """What a process restart does to the trail: memory is gone, disk is not."""
    api._POLL_LAST.clear()
    with api._THREAD_CACHE_LOCK:
        api._THREAD_CACHE.clear()


@pytest.fixture()
def harness(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_TRAIL_CACHE_DB", str(tmp_path / "trail_cache.db"))
    provider_breaker.reset()
    api._graph_breaker_reset()
    state = {"store": Store({"type": "email", "draft_id": "AAMkReal",
                             "conversation_key": CONV}),
             "calls": [], "mode": "ok", "tag": "v1",
             "done": threading.Event()}
    monkeypatch.setattr(api, "_user_from_session", lambda request: {"email": request.scope})
    monkeypatch.setattr(api, "_scope", lambda request: request.scope)
    monkeypatch.setattr(api, "_can_access", lambda task, request: True)
    monkeypatch.setattr(api, "_scoped_store", lambda request: state["store"])
    monkeypatch.setattr(api, "_poll_graph", lambda request, key, scoped=False: object())

    def _fake_payload(g, meta):
        state["calls"].append(threading.current_thread().name)
        try:
            if state["mode"] == "raise":
                raise AssertionError("Graph called on the request path")
            if state["mode"] == "gate":
                if threading.current_thread() is threading.main_thread():
                    raise AssertionError("Graph called on the request path")
                time.sleep(0.05)
            return _payload(state["tag"])
        finally:
            state["done"].set()

    monkeypatch.setattr(api, "_draft_thread_payload", _fake_payload)
    yield state
    provider_breaker.reset()
    api._graph_breaker_reset()


def _get(scope=OWNER, tn=4262, did="card-1"):
    resp = api.api_draft_thread(tn, did, Req(scope))
    return json.loads(resp.body)


def _wait_refresh(state, timeout=5.0):
    assert state["done"].wait(timeout), "no background refresh happened"
    deadline = time.time() + timeout
    while api._TRAIL_REFRESHING and time.time() < deadline:
        time.sleep(0.01)


def test_cold_cache_serves_persisted_trail_without_graph_then_refreshes(harness):
    first = _get()
    assert first == _payload("v1")
    _restart()
    harness["calls"].clear()
    harness["done"].clear()
    harness["mode"] = "gate"   # Graph on the request (main) thread raises
    harness["tag"] = "v2"
    t0 = time.monotonic()
    body = _get()
    took = time.monotonic() - t0
    # The persisted copy, unchanged in shape, with no Graph wait.
    assert body == first
    assert took < 0.05, f"request waited on Graph ({took:.3f}s)"
    assert "MainThread" not in harness["calls"]
    _wait_refresh(harness)
    assert harness["calls"] and all(n != "MainThread" for n in harness["calls"])
    # The refresh landed: memory now serves v2, and so does the disk copy.
    harness["mode"] = "raise"
    assert _get() == _payload("v2")
    _restart()
    assert _get()["messages"][0]["id"] == "m-v2"


def test_cold_cache_with_nothing_persisted_still_asks_graph(harness):
    body = _get()
    assert body == _payload("v1")
    assert harness["calls"] == ["MainThread"]


def test_persisted_trail_is_scoped_to_the_readers_mailbox(harness):
    _get(OWNER)
    _restart()
    harness["calls"].clear()
    harness["tag"] = "sharee"
    body = _get(SHAREE)
    assert harness["calls"] == ["MainThread"], "sharee served from the owner's disk copy"
    assert body == _payload("sharee")


def test_changed_conversation_misses_the_persisted_trail(harness):
    _get()
    _restart()
    harness["calls"].clear()
    harness["store"].meta = dict(harness["store"].meta, conversation_key="AAQkOther")
    harness["tag"] = "other"
    assert _get() == _payload("other")
    assert harness["calls"] == ["MainThread"]


def test_error_payload_is_never_persisted(harness, monkeypatch):
    monkeypatch.setattr(api, "_draft_thread_payload",
                        lambda g, meta: {"messages": [], "errors": {"thread": "bad"}})
    _get()
    _restart()
    key = api._thread_cache_key(OWNER, 4262, "card-1",
                                {"conversation_key": CONV, "draft_id": "AAMkReal"})
    assert api._trail_disk_get(key) is None
    # Not even a row: the store itself refuses an error payload.
    api._trail_disk_put(key, {"messages": [], "errors": {"thread": "bad"}})
    import sqlite3
    con = sqlite3.connect(api._trail_disk_path())
    try:
        assert con.execute("SELECT COUNT(*) FROM draft_trail").fetchone()[0] == 0
    finally:
        con.close()


def test_persisted_file_lives_at_the_configured_runtime_path(harness, tmp_path):
    _get()
    assert (tmp_path / "trail_cache.db").exists()


def test_trail_persisted_by_older_code_is_not_served_after_the_deploy(harness, monkeypatch):
    """When a deploy adds a field (body_html) to trail items, the first mount
    after the restart must not be served the older copy from disk (plain
    text only), or a sent table runs its cells together. A trail written under an
    older payload shape must be a miss, answered by Graph on the request."""
    import sqlite3
    key = api._thread_cache_key(OWNER, 12, "card-1",
                                {"conversation_key": CONV, "draft_id": "AAMkReal"})
    old = {"messages": [{"id": "m-sent", "body": "#ItemStatus", "attachments": []}],
           "errors": {}}
    api._trail_disk_put(key, _payload("warm"))  # creates the table
    con = sqlite3.connect(api._trail_disk_path())
    try:
        with con:
            con.execute("DELETE FROM draft_trail")
            # Exactly what the pre-version code wrote: the bare key, old shape.
            con.execute("INSERT INTO draft_trail (k, payload, saved_at) VALUES (?, ?, ?)",
                        (json.dumps(list(key)), json.dumps(old), time.time()))
    finally:
        con.close()
    _restart()
    harness["calls"].clear()
    fresh = {"messages": [{"id": "m-sent", "body": "#ItemStatus", "attachments": [],
                           "body_html": "<table><tr><td>2</td></tr></table>"}],
             "errors": {}}
    harness["store"].meta = {"type": "email", "draft_id": "AAMkReal",
                             "conversation_key": CONV}
    monkeypatch.setattr(api, "_draft_thread_payload",
                        lambda g, meta: harness["calls"].append("MainThread") or fresh)
    body = _get(tn=12)
    assert body == fresh, "served the trail persisted by older code"
    assert harness["calls"] == ["MainThread"]
    # And the fresh copy IS what a later restart serves.
    _restart()
    harness["mode"] = "raise"
    assert api._trail_disk_get(key) == fresh
