"""GET /api/tasks/{n}/messages opens ONE SQLite connection per poll.

slow_diag6: each poll ran 6-10 queries, each on a fresh Store._conn() (connect +
PRAGMA + close), the convoy-prone shape of the authz storm. These pin the fix:
a bounded connection count for an idle and a live task, byte-identical bodies,
and the same scoping (another owner's task is still a 404).

Paths are relative to this file: the gate runs this in a detached worktree.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.web.tests.test_api_chat import app, client, store, vulcan_env, _login  # noqa: E402,F401
from neo.core import storage as _storage  # noqa: E402

ME = "alex@example.com"


def _seed(store, *, live=False, owner=ME):
    now = int(time.time())
    n, _ = store.get_or_create_task(
        thread_ts=f"thr-{owner}-{now}-{live}", session_uuid="s", conversation_id="c",
        local_task_id="1", user_message="hello", now=now, task_kind="dm_claude",
        owner_email=owner,
    )
    store.append_vulcan_message(task_number=n, author=owner, source="vulcan",
                                kind="message", body="hello", now=now)
    store.append_vulcan_message(task_number=n, author="echo", source="vulcan",
                                kind="message", body="hi back", now=now + 1)
    if live:
        store.update_task(n, status="pending")
        try:
            store.touch_task(n, now=now)
        except AttributeError:
            pass
        store.append_vulcan_message(task_number=n, author="echo", source="vulcan",
                                    kind="progress", body="⏳ Working — step 2", now=now + 2)
    return n


def _count(monkeypatch):
    calls = []
    real = _storage.Store._conn

    def counting(self):
        import traceback
        calls.append([f.name for f in traceback.extract_stack(limit=6)[:-1]])
        return real(self)

    monkeypatch.setattr(_storage.Store, "_conn", counting)
    return calls


def test_an_idle_poll_is_one_connection(client, app, store, monkeypatch):
    _login(client, app)
    n = _seed(store)
    assert client.get(f"/api/tasks/{n}/messages?since=0").status_code == 200  # warm
    calls = _count(monkeypatch)
    r = client.get(f"/api/tasks/{n}/messages?since=0")
    assert r.status_code == 200
    assert len(calls) <= 1, f"{len(calls)}: " + " | ".join(">".join(c[-3:]) for c in calls)


def test_a_live_poll_is_one_connection(client, app, store, monkeypatch):
    _login(client, app)
    n = _seed(store, live=True)
    assert client.get(f"/api/tasks/{n}/messages?since=0").status_code == 200
    calls = _count(monkeypatch)
    r = client.get(f"/api/tasks/{n}/messages?since=0")
    assert r.status_code == 200
    assert r.json().get("is_live"), "seed must take the live branch"
    assert len(calls) <= 1, f"{len(calls)}: " + " | ".join(">".join(c[-3:]) for c in calls)


def test_the_poll_body_is_unchanged_by_sharing_a_connection(client, app, store, monkeypatch):
    """Same bytes as the per-query-connection path (conn= not passed)."""
    _login(client, app)
    for live in (False, True):
        n = _seed(store, live=live)
        shared = client.get(f"/api/tasks/{n}/messages?since=0").content
        # Force the legacy shape: every helper ignores conn= and opens its own.
        for name in ("get_task", "list_vulcan_messages", "reactions_version",
                     "edits_version", "newest_vulcan_message", "task_shared_with"):
            real = getattr(_storage.Store, name)
            monkeypatch.setattr(_storage.Store, name,
                                (lambda real: lambda self, *a, conn=None, **k: real(self, *a, **k))(real))
        legacy = client.get(f"/api/tasks/{n}/messages?since=0").content
        monkeypatch.undo()
        assert shared == legacy


def test_another_owners_task_is_still_404(client, app, store, monkeypatch):
    # Pin the flag: ownership scoping is OFF unless VULCAN_MULTI_USER is set,
    # and CI's environment does not set it (it passed only where the ambient
    # env did). Same pin as test_api_chat's guest tests.
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    _login(client, app)
    n = _seed(store, owner="someone-else@example.com")
    assert client.get(f"/api/tasks/{n}/messages?since=0").status_code == 404
    # ...and the gate is not just refusing everything: the requester's own task
    # (its own conversation key; _seed's would RESUME the task above) is a 200.
    mine, _ = store.get_or_create_task(
        thread_ts="thr-mine", session_uuid="s", conversation_id="c-mine",
        local_task_id="1", user_message="mine", now=int(time.time()),
        task_kind="dm_claude", owner_email=ME)
    assert mine != n
    assert client.get(f"/api/tasks/{mine}/messages?since=0").status_code == 200
