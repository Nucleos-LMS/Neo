"""Thread opens read only the tail they return.

/api/tasks/{n}?tail=60, the ?before= scroll-back page and every live-turn
poll used to load and dict-build EVERY row of the thread, then slice. On a
5,700-row thread that was ~50 ms per open. They now use bounded queries.

Correctness bar: the answer is byte-identical to the old full-read-then-slice.
Each test runs the endpoint twice over the same real SQLite thread — once
through the real Store (bounded reads) and once through a view that hides the
bounded methods, which takes the old full-read path — and compares the JSON.

The fixture thread is built to break naive rewrites:
  * created_at order disagrees with id order (rows back-dated), so an
    ``ORDER BY id DESC`` tail would return different rows;
  * progress rows and empty-kind rows sit inside the window;
  * pending cards (and a superseded / a confirmed one) sit far outside it.

Mutations: order the tail by id, drop the COALESCE on kind, or feed
_pending_action_rows only the window, and these fail.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
for _p in (str(_REPO),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

TASK = 77
OTHER = 78
VIEWER = "alex@example.com"
BOUNDED = ("list_vulcan_messages_tail", "list_vulcan_messages_of_kinds",
           "newest_vulcan_message")


@pytest.fixture()
def store(tmp_path, monkeypatch):
    for k in ("NEO_TURN_TOKEN", "ECHO_TURN_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    from neo.core.storage import Store
    s = Store(tmp_path / "tail.db")
    t = 1_000_000

    def add(task=TASK, **kw):
        nonlocal t
        t += 10
        kw.setdefault("author", "user")
        kw.setdefault("source", "web")
        now = kw.pop("now", t)
        return s.append_vulcan_message(task_number=task, now=now, **kw)

    # Old pending cards, far above any tail window.
    add(kind="draft", author="echo", draft_id="d-old",
        draft_meta_json=json.dumps({"type": "email", "to": "x@y.com", "subject": "s"}),
        body="draft 1")
    add(kind="draft", author="echo", draft_id="d-gone",
        draft_meta_json=json.dumps({"type": "email", "subject": "gone"}), body="gone")
    add(kind="draft", author="echo", draft_id="d-new",
        draft_meta_json=json.dumps({"type": "email", "subject": "new",
                                    "supersedes": ["d-gone"]}), body="replaces")
    add(kind="connect", author="echo", action_id="c-1",
        draft_meta_json=json.dumps({"app": "github_web"}), body="connect")
    for i in range(140):
        kind = ("progress" if i % 7 == 0 else
                "" if i % 11 == 0 else
                "message")
        author = "echo" if i % 2 else "user"
        add(kind=kind, author=author, body=f"line {i}")
        add(task=OTHER, body=f"other {i}")  # interleaved ids from another task
    # Back-dated rows: high ids whose created_at lands mid-thread, so
    # created_at order != id order (623 such inversions on the real DB).
    for i in range(12):
        add(body=f"backdated {i}", author="echo", now=1_000_000 + 900 + i * 25)
    add(kind="progress", author="echo", body="⏳ Working — using Bash")
    add(kind="message", author="Echo", body="Checking the logs now.\nmore")
    add(kind="progress", author="echo", body="⏳ Working — using Read",
        now=1_000_000 + 1500)  # an old-dated progress row with a high id
    return s


class _FullReadOnly:
    """The same store minus the bounded reads: the endpoint falls back to the
    old full-read-then-slice code, which is the reference answer."""

    def __init__(self, base):
        self._b = base

    def __getattr__(self, name):
        if name in BOUNDED:
            raise AttributeError(name)
        return getattr(self._b, name)


class _Req:
    def __init__(self, params=None, store=None):
        self.app = SimpleNamespace(state=SimpleNamespace(store=store))
        self.query_params = params or {}
        self.session = {"user": {"email": VIEWER}}
        self.headers = {}


def _call(monkeypatch, store_obj, fn_name, *args, params=None, **kw):
    from neo.web.routes import api
    task = {"task_number": TASK, "owner_email": VIEWER, "status": "done",
            "user_message": "hi", "started_at": 1, "last_active_at": 2}
    monkeypatch.setattr(api, "_user_from_session", lambda r: {"email": VIEWER})
    monkeypatch.setattr(api, "_scoped_store", lambda r: store_obj)
    monkeypatch.setattr(api, "_can_access", lambda t, r: True)
    if isinstance(store_obj, _FullReadOnly):
        store_obj.get_task = lambda n, **k: dict(task)
    else:
        monkeypatch.setattr(store_obj, "get_task", lambda n, **k: dict(task), raising=False)
    resp = getattr(api, fn_name)(*args, _Req(params, store_obj), **kw)
    if asyncio.iscoroutine(resp):
        resp = asyncio.run(resp)
    return json.loads(resp.body)


def _both(monkeypatch, store, fn_name, *args, params=None, **kw):
    new = _call(monkeypatch, store, fn_name, *args, params=params, **kw)
    old = _call(monkeypatch, _FullReadOnly(store), fn_name, *args, params=params, **kw)
    return old, new


@pytest.mark.parametrize("tail", [1, 5, 60, 160, 400])
def test_task_detail_tail_is_byte_identical(monkeypatch, store, tail):
    old, new = _both(monkeypatch, store, "api_task_detail", TASK,
                     params={"tail": str(tail)})
    for k in ("messages", "has_more_before", "pending_cards", "last_id"):
        assert json.dumps(new[k], sort_keys=True) == json.dumps(old[k], sort_keys=True), k
    if tail <= 60:
        assert new["has_more_before"] is True
        # the old cards outside the window still come back, superseded one not
        ids = {(c.get("draft_id") or c.get("action_id")) for c in new["pending_cards"]}
        assert "d-gone" not in ids and ids, ids


def test_task_detail_full_read_unchanged(monkeypatch, store):
    old, new = _both(monkeypatch, store, "api_task_detail", TASK)
    assert json.dumps(new["messages"], sort_keys=True) == json.dumps(old["messages"], sort_keys=True)
    assert new["has_more_before"] is False and new["pending_cards"] == []


@pytest.mark.parametrize("before_rank,limit", [(0, 60), (30, 10), (100, 60),
                                               (-1, 5), (5, 200), (2, 1)])
def test_scrollback_page_is_byte_identical(monkeypatch, store, before_rank, limit):
    ids = [m["id"] for m in store.list_vulcan_messages(TASK)]
    before = sorted(ids)[before_rank] if before_rank >= 0 else max(ids) + 1
    old, new = _both(monkeypatch, store, "api_poll_messages", TASK,
                     before=before, limit=limit)
    assert json.dumps(new, sort_keys=True) == json.dumps(old, sort_keys=True)


def test_store_bounded_reads_equal_the_full_read(store):
    full = store.list_vulcan_messages(TASK)
    nonprog = [m for m in full if (m.get("kind") or "") != "progress"]
    # the fixture really does disagree with id order
    assert [m["id"] for m in nonprog] != sorted(m["id"] for m in nonprog)
    assert any(m["kind"] == "" for m in nonprog)
    for n in (1, 3, 60, len(nonprog), len(nonprog) + 5):
        assert store.list_vulcan_messages_tail(TASK, n) == nonprog[-n:]
    for b in sorted(m["id"] for m in full)[::17]:
        want = [m for m in nonprog if m["id"] < b]
        assert store.list_vulcan_messages_tail(TASK, 9, before_id=b) == want[-9:]
    assert store.list_vulcan_messages_tail(TASK, 0) == []
    kinds = ("draft", "connect", "secret", "action_confirm")
    assert store.list_vulcan_messages_of_kinds(TASK, kinds) == \
        [m for m in full if (m.get("kind") or "") in kinds]
    prog = [m for m in full if m.get("kind") == "progress"]
    assert store.newest_vulcan_message(TASK, kind="progress") == prog[-1]
    narr = [m for m in full if m.get("kind") == "message"
            and (m.get("author") or "").lower() == "echo"]
    assert store.newest_vulcan_message(TASK, kind="message", author="echo") == narr[-1]
    assert store.newest_vulcan_message(999, kind="progress") is None


def test_live_poll_activity_is_identical(monkeypatch, store):
    from neo.web.routes import api, tasks as tasks_mod
    monkeypatch.setattr(api, "_is_live", lambda t: True)
    monkeypatch.setattr(tasks_mod, "turn_start_ts", lambda b, t: 0)
    monkeypatch.setattr(tasks_mod, "read_live_activity", lambda *a, **k: None)
    ids = sorted(m["id"] for m in store.list_vulcan_messages(TASK))
    old, new = _both(monkeypatch, store, "api_poll_messages", TASK, since=ids[-3])
    assert new["activity"] == old["activity"]
    assert new["activity"] is not None
    # newest by created_at, not by id: the back-dated progress row loses
    assert new["activity"]["label"] == "Running a command"
    # And with progress settled ("✅"), the fallback picks the same line (a safe plain one, never a posted message).
    store.append_vulcan_message(task_number=TASK, author="echo", source="web",
                                kind="progress", body="✅ Done", now=2_000_000)
    old, new = _both(monkeypatch, store, "api_poll_messages", TASK, since=ids[-1])
    assert new["activity"] == old["activity"]


def test_scoped_store_gates_the_bounded_reads(store):
    from neo.core.storage import ScopedStore
    sc = ScopedStore.__new__(ScopedStore)
    sc._base = store
    sc.get_task = lambda n, **k: None  # a task this owner cannot see
    assert ScopedStore.list_vulcan_messages_tail(sc, TASK, 5) == []
    assert ScopedStore.list_vulcan_messages_of_kinds(sc, TASK, ("draft",)) == []
    assert ScopedStore.newest_vulcan_message(sc, TASK, kind="progress") is None
