"""GET /api/tasks carries who each row is shared with.

The task list shows a compact "shared with" chip (overlapping initials + "+N")
per card. Pinned here:

  * each row carries ``shares: [{email, name, initials}]`` in share order, and
    a row with no shares carries no key at all;
  * initials come from the users table's display name when there is one, else
    the email local part;
  * it is ONE batched query for the page (``Store.task_shares_for``), never a
    ``list_task_shares`` per row;
  * scoping is unchanged: a task the viewer can't see never appears, and a
    task shared WITH the viewer still shows its share list.

Paths are relative to this file: the gate runs this in a detached worktree.
"""
from __future__ import annotations

import time
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.web.tests.test_api_chat import app, client, store, vulcan_env, _login  # noqa: E402,F401
from neo.core import storage as _storage  # noqa: E402
from neo.web.routes import api as _api  # noqa: E402

import pytest  # noqa: E402

ME = "alex@example.com"
OTHER = "someone-else@example.com"


@pytest.fixture(params=["multi", "single"], autouse=True)
def _mode(request, monkeypatch):
    if request.param == "multi":
        monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    else:
        monkeypatch.delenv("VULCAN_MULTI_USER", raising=False)
    return request.param


@pytest.fixture(autouse=True)
def _cold_task_list():
    """Leave the task-list single-flight cache (api._TASKS_FLIGHT, 2s window,
    module-level) as cold as we found it. Every test here signs in as
    alex@example.com, so the body cached by our last GET /api/tasks has the
    same key as the NEXT test file's first list call — on a fast CI runner
    test_task_msg_count_parity read our rows (task 1 = 1 message) and failed
    `assert 1 == 7`. Clearing only before our own request was half the job."""
    _api._forget_task_list()
    yield
    _api._forget_task_list()


def _task(store, owner, i):
    now = int(time.time()) - 1000 + i
    n, _ = store.get_or_create_task(
        thread_ts=f"thr-share-{owner}-{i}-{now}", session_uuid="s", conversation_id="c",
        local_task_id=str(i), user_message=f"hello {i}", now=now,
        task_kind="dm_claude", owner_email=owner,
    )
    store.append_vulcan_message(task_number=n, author=owner, source="vulcan",
                                kind="message", body=f"q{i}", now=now)
    return n


def _list(client):
    _api._forget_task_list()
    r = client.get("/api/tasks")
    assert r.status_code == 200
    return {t["task_number"]: t for t in r.json()["tasks"]}


# ---------------------------------------------------------------- initials

@pytest.mark.parametrize("email,name,want", [
    ("jordan.rivera@example.com", None, "JR"),
    ("jordan@example.com", None, "J"),
    ("sam_de-luca+x@example.com", None, "SL"),
    ("whoever@x.com", "Avery Quinn", "AQ"),
    ("whoever@x.com", "Cher", "C"),
    ("whoever@x.com", "  Mary Ann  Smith ", "MS"),
    ("", None, "?"),
])
def test_share_initials(email, name, want):
    assert _api._share_initials(email, name) == want


# ---------------------------------------------------------------- storage

def test_task_shares_for_is_batched_and_named(tmp_path):
    s = _storage.Store(tmp_path / "state.db")
    a = _task(s, ME, 1)
    b = _task(s, ME, 2)
    c = _task(s, ME, 3)
    s.upsert_user("bea.named@example.com", name="Beatrice Named")
    s.share_task(a, "zed@example.com", shared_by=ME, now=100)
    s.share_task(a, "bea.named@example.com", shared_by=ME, now=200)
    s.share_task(b, "solo@example.com", shared_by=ME, now=150)
    got = s.task_shares_for([a, b, c, None, 0])
    assert got[a] == [
        {"email": "zed@example.com", "name": None},
        {"email": "bea.named@example.com", "name": "Beatrice Named"},
    ]
    assert got[b] == [{"email": "solo@example.com", "name": None}]
    assert c not in got
    assert s.task_shares_for([]) == {}


# ---------------------------------------------------------------- route

def test_list_rows_carry_shares(client, app, store, monkeypatch):
    _login(client, app)
    none_ = _task(store, ME, 1)
    two = _task(store, ME, 2)
    seven = _task(store, ME, 3)
    store.upsert_user("pat.lee@example.com", name="Patricia Lee")
    store.share_task(two, "pat.lee@example.com", shared_by=ME, now=10)
    store.share_task(two, "sam.ortiz@example.com", shared_by=ME, now=20)
    for i in range(7):
        store.share_task(seven, f"user{i}.x@example.com", shared_by=ME, now=30 + i)

    rows = _list(client)
    assert "shares" not in rows[none_]
    assert rows[two]["shares"] == [
        {"email": "pat.lee@example.com", "name": "Patricia Lee", "initials": "PL"},
        {"email": "sam.ortiz@example.com", "name": None, "initials": "SO"},
    ]
    assert [s["email"] for s in rows[seven]["shares"]] == [
        f"user{i}.x@example.com" for i in range(7)]


def test_no_per_row_share_lookups(client, app, store, monkeypatch):
    _login(client, app)
    for i in range(6):
        n = _task(store, ME, 10 + i)
        store.share_task(n, f"p{i}@example.com", shared_by=ME)
    per_row = []
    real = _storage.Store.list_task_shares
    monkeypatch.setattr(_storage.Store, "list_task_shares",
                        lambda self, tn: per_row.append(tn) or real(self, tn))
    batched = []
    real_b = _storage.Store.task_shares_for
    monkeypatch.setattr(_storage.Store, "task_shares_for",
                        lambda self, tns, **kw: batched.append(list(tns)) or real_b(self, tns, **kw))
    rows = _list(client)
    assert sum(1 for r in rows.values() if r.get("shares")) >= 6
    assert per_row == [], "task list must not call list_task_shares per row"
    assert len(batched) == 1


def test_scope_shared_with_me_and_hidden(client, app, store, monkeypatch, _mode):
    _login(client, app)
    theirs = _task(store, OTHER, 99)
    store.share_task(theirs, ME, shared_by=OTHER, now=10)
    store.share_task(theirs, "third@example.com", shared_by=OTHER, now=20)
    hidden = _task(store, OTHER, 98)
    store.share_task(hidden, "fourth@example.com", shared_by=OTHER)

    rows = _list(client)
    if _mode == "multi":
        assert hidden not in rows, "a task the viewer can't see never appears"
        assert rows[theirs].get("shared_with_me") is True
    assert [s["email"] for s in rows[theirs]["shares"]] == [ME, "third@example.com"]
