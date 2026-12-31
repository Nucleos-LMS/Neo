"""/api/tasks/search answers fast (round 2).

Round 1 capped the rank answer at 50 numbers. That took the 4-7s spikes down
to ~1.5-2.5s, but every search still waited on the Haiku rerank (~1-1.8s even
for a short answer, since it reads ~24k input tokens; 5-6.5s when an answer
still runs long), and the same query typed twice paid that twice. Measured on
loopback after round 1 (20:37 PT): 1.7s, 6.7s (same query repeated,
and degraded to the substring fallback), 5.1s, 1.5s, 4.2s, 2.0s.

Pinned here:
1. ``fast=1`` returns retrieval hits (FTS + keyword) with NO model call.
2. A repeated query is served from a per-scope cache, not a second model call.
3. A degraded (fallback) answer is never cached.
4. A cache hit is re-gated through the owner-gated store; a task write clears it.
5. The preview can only contain tasks the ranker could have returned (scope).
"""
from __future__ import annotations

import time

import pytest

from neo.core import storage
from neo.web import task_search
from neo.web.routes import api as api_routes

from .test_api_chat import (  # noqa: F401  (fixtures)
    app,
    client,
    store,
    vulcan_env,
    _login,
)

ALEX = "alex@example.com"
MEMBER_A = "member_a@example.com"
T0 = 1_749_945_600
JSON = {"accept": "application/json"}


@pytest.fixture(autouse=True)
def _clean_cache():
    api_routes._SEARCH_CACHE.clear()
    api_routes._SEARCH_LOCKS.clear()
    yield
    api_routes._SEARCH_CACHE.clear()
    api_routes._SEARCH_LOCKS.clear()


def _task(st, i, msg, owner=None):
    n, _ = st.get_or_create_task(
        thread_ts=f"t-{i}", session_uuid=f"s-{i}", conversation_id=f"c-{i}",
        local_task_id="1", user_message=msg, now=T0 + i, owner_email=owner)
    return n


# --------------------------------------------------------------------------
# task_search.retrieve — the no-model preview
# --------------------------------------------------------------------------

def test_retrieve_never_calls_the_model(tmp_path, monkeypatch):
    st = storage.Store(tmp_path / "state.db")
    hit = _task(st, 1, "Rivertown logistics review")
    other = _task(st, 2, "Quarterly budget")

    def boom(*a, **k):
        raise AssertionError("retrieve() must not call the ranker")
    monkeypatch.setattr(task_search, "_rank", boom)
    monkeypatch.setattr(task_search.intelligence, "complete_json", boom)
    out = task_search.retrieve(st, "rivertown")
    assert out == [hit]
    assert other not in out, "recency-only tasks are not retrieval hits"


def test_retrieve_is_a_subset_of_the_ranker_candidates(tmp_path, monkeypatch):
    """The preview may never show a task the ranked answer could not."""
    st = storage.Store(tmp_path / "state.db")
    for i in range(30):
        _task(st, i, f"deal review {i}" if i % 2 else f"unrelated {i}")
    seen = {}

    def _rank(q, items):
        seen["c"] = [n for n, _ in items]
        return []
    monkeypatch.setattr(task_search, "_rank", _rank)
    task_search.search(st, "deal review")
    fast = task_search.retrieve(st, "deal review")
    assert fast and set(fast) <= set(seen["c"])
    assert len(fast) <= task_search._MAX_RESULTS


def test_retrieve_is_owner_scoped(tmp_path):
    st = storage.Store(tmp_path / "state.db")
    st.add_invited_user(email=ALEX, role="owner", allow_external_elevated=True)
    st.add_invited_user(email=MEMBER_A, role="member")
    alices = _task(st, 1, "Blair private Rivertown deal", owner=MEMBER_A)
    alexs = _task(st, 2, "Alex private Rivertown deal", owner=ALEX)
    got = task_search.retrieve(st.for_owner(MEMBER_A), "rivertown")
    assert alices in got and alexs not in got


def test_search_reports_whether_the_model_ranked(tmp_path, monkeypatch):
    st = storage.Store(tmp_path / "state.db")
    n = _task(st, 1, "Rivertown logistics")
    info: dict = {}
    monkeypatch.setattr(task_search, "_rank", lambda q, items: None)
    task_search.search(st, "rivertown", info=info)
    assert info == {"ranked": False}
    monkeypatch.setattr(task_search, "_rank", lambda q, items: [n])
    assert task_search.search(st, "rivertown", info=info) == [n]
    assert info == {"ranked": True}


def test_rank_token_budget_is_tight(monkeypatch):
    """A runaway answer now stops at ~half the old 1024-token (5-6.5s) cap."""
    seen = {}

    def fake(prompt, **kw):
        seen.update(kw)
        return {"task_numbers": [1]}
    monkeypatch.setattr(task_search.intelligence, "complete_json", fake)
    task_search._rank("deal", [(1, "deal")])
    assert seen["max_tokens"] <= 512
    assert task_search._MAX_RESULTS * 8 <= seen["max_tokens"]


# --------------------------------------------------------------------------
# the route: cache + fast preview
# --------------------------------------------------------------------------

def _counting_search(monkeypatch, nums, *, ranked=True):
    calls = []

    def fake(store, q, *, requester=None, info=None, **kw):
        calls.append(q)
        if info is not None:
            info["ranked"] = ranked
        return list(nums)
    monkeypatch.setattr(task_search, "search", fake)
    return calls


def test_a_repeated_query_is_not_ranked_twice(client, app, store, monkeypatch):
    _login(client, app)
    n = _task(store, 1, "Deploy freeze plan")
    calls = _counting_search(monkeypatch, [n])
    for q in ("deploy freeze", "Deploy  Freeze"):
        r = client.get("/api/tasks/search", params={"q": q}, headers=JSON)
        assert r.status_code == 200 and r.json()["task_numbers"] == [n]
    assert calls == ["deploy freeze"], "second identical query hit the model again"


def test_a_fallback_answer_is_not_cached(client, app, store, monkeypatch):
    _login(client, app)
    n = _task(store, 1, "Deploy freeze plan")
    calls = _counting_search(monkeypatch, [n], ranked=False)
    client.get("/api/tasks/search", params={"q": "deploy freeze"}, headers=JSON)
    client.get("/api/tasks/search", params={"q": "deploy freeze"}, headers=JSON)
    assert len(calls) == 2


def test_fast_preview_makes_no_model_call(client, app, store, monkeypatch):
    _login(client, app)
    n = _task(store, 1, "Rivertown logistics")

    def boom(*a, **k):
        raise AssertionError("fast=1 must not rank")
    monkeypatch.setattr(task_search, "_rank", boom)
    monkeypatch.setattr(task_search.intelligence, "complete_json", boom)
    t0 = time.monotonic()
    r = client.get("/api/tasks/search", params={"q": "rivertown", "fast": 1},
                   headers=JSON)
    assert r.status_code == 200
    assert r.json() == {"task_numbers": [n], "ranked": False}
    assert time.monotonic() - t0 < 2.0


def test_fast_returns_the_cached_ranked_answer(client, app, store, monkeypatch):
    _login(client, app)
    a = _task(store, 1, "Rivertown logistics")
    b = _task(store, 2, "Acme shipping")
    _counting_search(monkeypatch, [b, a])
    client.get("/api/tasks/search", params={"q": "rivertown"}, headers=JSON)
    r = client.get("/api/tasks/search", params={"q": "rivertown", "fast": 1},
                   headers=JSON)
    assert r.json() == {"task_numbers": [b, a], "ranked": True}


def test_a_cache_hit_is_regated_through_the_scoped_store(client, app, store, monkeypatch):
    """A task the viewer can no longer see drops out of a cached answer."""
    _login(client, app)
    a = _task(store, 1, "Rivertown logistics")
    _counting_search(monkeypatch, [a, 999_999])  # 999999: no such task
    r = client.get("/api/tasks/search", params={"q": "rivertown"}, headers=JSON)
    assert r.json()["task_numbers"] == [a, 999_999]  # first answer: as ranked
    r = client.get("/api/tasks/search", params={"q": "rivertown"}, headers=JSON)
    assert r.json()["task_numbers"] == [a]


def test_a_task_write_clears_the_search_cache(client, app, store, monkeypatch):
    _login(client, app)
    a = _task(store, 1, "Rivertown logistics")
    calls = _counting_search(monkeypatch, [a])
    client.get("/api/tasks/search", params={"q": "rivertown"}, headers=JSON)
    api_routes._forget_task_list()
    client.get("/api/tasks/search", params={"q": "rivertown"}, headers=JSON)
    assert len(calls) == 2


def test_cache_key_separates_scope_and_viewer():
    class _R:
        def __init__(self, scope, viewer):
            self.scope, self.viewer = scope, viewer
    import neo.web.routes.api as m
    orig_scope, orig_viewer = m._scope, m._viewer_of
    try:
        m._scope = lambda r: r.scope
        m._viewer_of = lambda r: r.viewer
        k = {m._search_key(_R(s, v), "Deploy Freeze")
             for s, v in [(ALEX, ALEX), (MEMBER_A, MEMBER_A), (MEMBER_A, ALEX), (None, ALEX)]}
        assert len(k) == 4
    finally:
        m._scope, m._viewer_of = orig_scope, orig_viewer
