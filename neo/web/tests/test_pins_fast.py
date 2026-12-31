"""GET /api/pins on one connection, with indexed newest-card lookups.

A 30-pin dock opened 44 connections (get_task per pin)
and read every card pin's WHOLE thread (up to 5,800 rows) to keep one row:
~270 ms idle, 1-2.5 s under load, because every new connection re-parses the
47 KB schema. These tests pin the new shape AND that it answers exactly what
the old full-thread scan answered.
"""
from __future__ import annotations

import itertools
import json
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402


class _FakeOAuthClient:
    def __init__(self, userinfo): self.userinfo = userinfo
    async def authorize_access_token(self, request): return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo): self.userinfo = userinfo
    def create_client(self, name): return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "pins.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.org")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(app): return TestClient(app, base_url="https://testserver")


@pytest.fixture
def store(app): return app.state.store


def _login(client, app, email="alex@example.org"):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


_seq = itertools.count()


def _task(store, msg="Pinned work"):
    now = int(time.time())
    n, _ = store.get_or_create_task(
        thread_ts=f"thr-{now}-{next(_seq)}", session_uuid="s",
        conversation_id=f"c{next(_seq)}", local_task_id="1",
        user_message=msg, now=now,
        task_kind="dm_claude")
    return n


def _msg(store, n, now, **kw):
    kw.setdefault("source", "web")
    kw.setdefault("author", "echo")
    return store.append_vulcan_message(task_number=n, now=now, **kw)


def _tricky_thread(store):
    """Rows built to catch every way an indexed lookup can drift from the
    scan: created_at out of id order, created_at ties, a draft_id that wins
    over a matching action_id, blank draft ids, wrong kinds, progress rows."""
    n = _task(store)
    other = _task(store, "Another task")
    ids = {}
    t = 1_000_000
    meta = lambda v: json.dumps({"type": "cart", "rev": v})  # noqa: E731
    ids["late_first"] = _msg(store, n, t + 50, kind="draft", draft_id="c1",
                             draft_meta_json=meta("late-inserted-first"))
    _msg(store, n, t + 10, kind="draft", draft_id="c1", draft_meta_json=meta("old"))
    # Tie on created_at: the higher id wins.
    _msg(store, n, t + 50, kind="draft", draft_id="c2", draft_meta_json=meta("tie-a"))
    _msg(store, n, t + 50, kind="draft", draft_id="c2", draft_meta_json=meta("tie-b"))
    # draft_id set -> its identity is the draft_id even when action_id matches.
    _msg(store, n, t + 60, kind="action_confirm", draft_id="zzz", action_id="a1",
         draft_meta_json="{}")
    _msg(store, n, t + 20, kind="action_confirm", action_id="a1", draft_meta_json="{}")
    _msg(store, n, t + 30, kind="action_confirm", draft_id="", action_id="a1",
         draft_meta_json="{}")
    # Wrong kinds never count.
    _msg(store, n, t + 90, kind="progress", draft_id="c1", draft_meta_json=meta("progress"))
    _msg(store, n, t + 90, kind="message", draft_id="c2", body="not a card")
    _msg(store, n, t + 5, kind="connect", draft_id="conn-1", draft_meta_json="{}")
    _msg(store, n, t + 6, kind="secret", action_id="sec-1", draft_meta_json="{}")
    # The same card id in ANOTHER task never leaks in.
    _msg(store, other, t + 99, kind="draft", draft_id="c1", draft_meta_json=meta("other-task"))
    ids["plain"] = _msg(store, n, t + 40, kind="message", body="hello")
    ids["tool"] = _msg(store, n, t + 41, kind="tool", body="ran", tool_name="Bash")
    ids["other_plain"] = _msg(store, other, t + 42, kind="message", body="elsewhere")
    return n, other, ids


def test_indexed_lookup_equals_the_full_thread_scan(store):
    from neo.web.routes import api as A
    n, other, ids = _tricky_thread(store)
    card_ids = ["c1", "c2", "a1", "zzz", "conn-1", "sec-1", "ghost", "",
                f"msg:{ids['plain']}", f"msg:{ids['tool']}",
                f"msg:{ids['other_plain']}", f"msg:0{ids['plain']}",
                "msg:abc", "msg:", f"msg:{ids['late_first']}"]
    seen_hits = 0
    for tn in (n, other):
        for cid in card_ids:
            new = A._newest_card_row(store, tn, cid)
            old = A._newest_card_row_scan(store, tn, cid)
            assert new == old, (tn, cid, new, old)
            seen_hits += new is not None
    assert seen_hits >= 7  # the fixture really exercises hits, not just misses
    # Spot-check the order rule the equivalence rests on.
    assert json.loads(A._newest_card_row(store, n, "c1")["draft_meta_json"])["rev"] \
        == "late-inserted-first"
    assert json.loads(A._newest_card_row(store, n, "c2")["draft_meta_json"])["rev"] == "tie-b"


def test_newest_card_lookup_never_reads_the_whole_thread(store, monkeypatch):
    from neo.web.routes import api as A
    n, _other, ids = _tricky_thread(store)

    def boom(*a, **kw):
        raise AssertionError("full-thread read on the pins path")
    monkeypatch.setattr(store, "list_vulcan_messages", boom)
    assert A._newest_card_row(store, n, "c1") is not None
    assert A._newest_card_row(store, n, f"msg:{ids['plain']}") is not None


def test_get_pins_uses_a_constant_number_of_connections(client, app, store, monkeypatch):
    """Twelve card pins and eight pane pins: the dock's reads share one
    connection (+1 for the settings read), not one or two per pin."""
    _login(client, app)
    for i in range(12):
        n = _task(store, f"card task {i}")
        _msg(store, n, int(time.time()), kind="draft", draft_id=f"d{i}",
             draft_meta_json=json.dumps({"type": "cart"}))
        assert client.post("/api/pins", json={"task": n, "card_id": f"d{i}"}).status_code == 200
    for i in range(8):
        n = _task(store, f"pane task {i}")
        r = client.post("/api/pins", json={"task": n, "card_id": "pane",
                                           "url": f"https://example.org/{i}"})
        assert r.status_code == 200, r.text
    before = client.get("/api/pins").json()
    assert len(before["pins"]) == 20 and all(p["available"] for p in before["pins"])

    real = type(store)._conn
    opened = {"n": 0}

    def counting(self):
        opened["n"] += 1
        return real(self)
    monkeypatch.setattr(type(store), "_conn", counting)
    j = client.get("/api/pins").json()
    assert j == before
    # One for the settings read, one for everything else. The old handler
    # opened one per pin for get_task plus two more per draft card (44 here).
    assert opened["n"] <= 3, opened["n"]
