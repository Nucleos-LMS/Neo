"""GET /api/tasks computes on ONE SQLite connection.

The list body (_api_tasks_body) ran list_recent_tasks, the batched get_tasks,
shared_task_numbers, _msg_counts, last_reads_for, newest_messages,
newest_cards, get_user and the per-row _enrich_header reads (task icon, blank
meeting, tool chips) each on a fresh Store._conn() (connect + PRAGMA + close),
the convoy-prone shape fixed for authz (row 2299) and /messages. These pin a
bounded connection count, byte-identical bodies, and unchanged scoping.

Paths are relative to this file: the gate runs this in a detached worktree.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.web.tests.test_api_chat import app, client, store, vulcan_env, _login  # noqa: E402,F401
from neo.core import storage as _storage  # noqa: E402
from neo.web.routes import api as _api  # noqa: E402

import pytest  # noqa: E402

ME = "alex@example.com"


@pytest.fixture(params=["multi", "single"], autouse=True)
def _mode(request, monkeypatch):
    """Both tenancy modes, pinned: CI leaves VULCAN_MULTI_USER unset, prod sets
    it. Multi-user is the hot path (scoped store, shares, unread reads)."""
    if request.param == "multi":
        monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    else:
        monkeypatch.delenv("VULCAN_MULTI_USER", raising=False)
    return request.param
OTHER = "someone-else@example.com"


def _task(store, owner, i, *, msg=True, tools=None, card=False, thread_ts=None):
    now = int(time.time()) - 1000 + i
    n, _ = store.get_or_create_task(
        thread_ts=thread_ts or f"thr-{owner}-{i}-{now}", session_uuid="s", conversation_id="c",
        local_task_id=str(i), user_message=f"hello {i}", now=now,
        task_kind="dm_claude", owner_email=owner,
    )
    if msg:
        store.append_vulcan_message(task_number=n, author=owner, source="vulcan",
                                    kind="message", body=f"q{i}", now=now)
        store.append_vulcan_message(task_number=n, author="echo", source="vulcan",
                                    kind="message", body=f"a{i}", now=now + 1)
    if tools:
        store.apply_turn_meta(n, tools=tools)
    if card:
        store.append_vulcan_message(
            task_number=n, author="echo", source="vulcan", kind="draft",
            body="card", now=now + 2,
            draft_meta_json=json.dumps({"type": "email", "draft_id": f"d{i}"}),
        )
    return n


def _seed(store):
    mine = [_task(store, ME, i, tools=(["gmail", "slack"] if i % 2 else None),
                  card=(i == 3)) for i in range(12)]
    # Read.AI meeting rows: _enrich_header reads readai_meetings per row (the
    # icon's domain tier and the blank-meeting flag). One captured, one blank.
    now = int(time.time())
    for mid, summary, parts in (("01MEETCAPTURED", "Pricing call", '[{"email": "a@example.org"}, {"email": "b@example.org"}]'),
                                ("01MEETBLANK", "", None)):
        store.upsert_readai_meeting(
            id=mid, title="Standup", start_time_ms=now * 1000, end_time_ms=now * 1000,
            owner_email=ME, participants_json=parts, summary=summary,
            action_items_json=None, transcript="", report_url=None,
            fetched_at=now, indexed_at=now)
        mine.append(_task(store, ME, 50 + len(mine), thread_ts=f"readai-{mid}"))
    store.mark_task_read(ME, mine[0], 10 ** 9)
    theirs = _task(store, OTHER, 99)
    store.share_task(theirs, ME, shared_by=OTHER)
    hidden = _task(store, OTHER, 98)
    return mine, theirs, hidden


def _count(monkeypatch):
    calls = []
    real = _storage.Store._conn

    def counting(self):
        import traceback
        calls.append([f.name for f in traceback.extract_stack(limit=7)[:-1]])
        return real(self)

    monkeypatch.setattr(_storage.Store, "_conn", counting)
    return calls


def _fresh_list(client):
    _api._forget_task_list()  # bypass the 2 s single-flight window
    return client.get("/api/tasks")


def _describe(calls):
    return " | ".join(">".join(c[-3:]) for c in calls)


def test_the_task_list_is_one_connection(client, app, store, monkeypatch):
    _login(client, app)
    _seed(store)
    assert _fresh_list(client).status_code == 200  # warm (schema, caches)
    calls = _count(monkeypatch)
    r = _fresh_list(client)
    assert r.status_code == 200
    assert len(r.json()["tasks"]) >= 15, "seed must reach the list"
    assert len(calls) <= 1, f"{len(calls)}: {_describe(calls)}"


def test_a_bin_view_is_one_connection(client, app, store, monkeypatch):
    _login(client, app)
    mine, _, _ = _seed(store)
    store.archive_task(mine[1])
    assert client.get("/api/tasks?view=archived").status_code == 200
    calls = _count(monkeypatch)
    _api._forget_task_list()
    r = client.get("/api/tasks?view=archived")
    assert r.status_code == 200
    assert len(calls) <= 1, f"{len(calls)}: {_describe(calls)}"


def _legacy(monkeypatch):
    """Force the old shape: every store read ignores conn= and opens its own."""
    for name in ("list_recent_tasks", "get_tasks", "get_task", "shared_task_numbers",
                 "last_reads_for", "newest_messages", "newest_cards", "get_user",
                 "list_lifecycle_tasks"):
        real = getattr(_storage.Store, name, None)
        if real is None:
            continue
        monkeypatch.setattr(_storage.Store, name,
                            (lambda real: lambda self, *a, conn=None, **k: real(self, *a, **k))(real))
    from neo.web import org_logos as _ol
    for name in ("is_blank_meeting", "task_domain", "task_icon_ref"):
        real = getattr(_ol, name)
        monkeypatch.setattr(_ol, name,
                            (lambda real: lambda *a, conn=None, **k: real(*a, **k))(real))
    real_counts = _api._msg_counts
    monkeypatch.setattr(_api, "_msg_counts",
                        lambda base, nums, conn=None: real_counts(base, nums))


def test_the_list_body_is_unchanged_by_sharing_a_connection(client, app, store, monkeypatch):
    _login(client, app)
    _seed(store)
    for view in ("", "archived", "deleted"):
        q = f"?view={view}" if view else ""
        _api._forget_task_list()
        shared = client.get(f"/api/tasks{q}")
        with pytest.MonkeyPatch.context() as mp:  # not monkeypatch.undo(): keep the env pin
            _legacy(mp)
            _api._forget_task_list()
            legacy = client.get(f"/api/tasks{q}")
        assert shared.status_code == legacy.status_code == 200
        assert shared.content == legacy.content
        assert shared.headers["etag"] == legacy.headers["etag"]


def test_scoping_and_flags_are_unchanged(client, app, store, _mode):
    if _mode != "multi":
        pytest.skip("owner scoping exists only with VULCAN_MULTI_USER on")
    _login(client, app)
    mine, theirs, hidden = _seed(store)
    body = _fresh_list(client).json()["tasks"]
    by_n = {h["task_number"]: h for h in body}
    assert hidden not in by_n
    assert by_n[theirs].get("shared_with_me") is True
    assert by_n[mine[0]]["unread"] is False
    assert by_n[mine[2]]["unread"] is True
    assert by_n[mine[2]]["msg_count"] == 2
    assert by_n[mine[3]]["needs_you"] in (True, False)
    assert by_n[mine[-1]]["blank"] is True
    assert by_n[mine[-2]]["blank"] is False


def test_etag_304_still_works(client, app, store):
    _login(client, app)
    _seed(store)
    r = _fresh_list(client)
    etag = r.headers["etag"]
    r2 = client.get("/api/tasks", headers={"If-None-Match": etag})
    assert r2.status_code == 304
