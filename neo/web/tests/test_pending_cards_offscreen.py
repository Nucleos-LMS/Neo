"""A pending card is NEVER off-screen — deterministically, in the read path.

A reply can say its drafts are "sitting on your screen awaiting your tap"
while the cards, though real, unsent and healthy in the store, are far
up-thread, outside the phone client's ?tail=60 window. The reader then sees a
promise and zero Send buttons.

Keying the fix off the reply's PHRASING (a regex over the prose that triggers
a re-append) depends on a catch phrase being uttered. The harness has to be
deterministic here, so the fix under test lives where determinism lives —
the read path:

1. GET /api/tasks/{n}?tail=N always computes the thread's still-pending
   actionable cards from the FULL row list (the same _card_is_pending
   predicate the threadcard and pin dock use) and returns the ones that fell
   OUTSIDE the tail window as ``pending_cards``. The client renders them as a
   fixed "awaiting your action" strip. Nothing anywhere depends on what the
   model wrote.
2. poll_scheduled_sends: a scheduled send whose draft the mailbox DEFINITIVELY
   says no longer exists (ErrorItemNotFound & friends) is CANCELED with a note
   in the thread, instead of retrying forever against one dead id.
"""
from __future__ import annotations

import json
import sys
import time
import types
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

from neo.web.routes.api import _pending_action_rows  # noqa: E402
from neo.web.routes.tasks import poll_scheduled_sends  # noqa: E402
from neo.web.routes import tasks as tasks_mod  # noqa: E402


# --------------------------------------------------------- the pure predicate

def _row(i, kind="draft", draft_id=None, meta=None, confirmed=0, **kw):
    r = {"id": i, "kind": kind, "confirmed": confirmed}
    if draft_id is not None:
        r["draft_id"] = draft_id
    if meta is not None:
        r["draft_meta_json"] = json.dumps(meta)
    r.update(kw)
    return r


def test_newest_row_per_draft_id_decides():
    """An unsent old row must not resurrect a card whose newest row is sent —
    and the reverse: a card re-emitted unsent stays pending."""
    rows = [
        _row(1, draft_id="a", meta={"type": "email"}),
        _row(2, draft_id="a", meta={"type": "email", "sent": True}),
        _row(3, draft_id="b", meta={"type": "email", "sent": True}),
        _row(4, draft_id="b", meta={"type": "email"}),
    ]
    assert [m["id"] for m in _pending_action_rows(rows)] == [4]


def test_settled_and_informational_cards_are_not_pending():
    rows = [
        _row(1, draft_id="sent", meta={"type": "email", "sent": True}),
        _row(2, draft_id="dis", meta={"type": "email", "dismissed": True}),
        _row(3, draft_id="sup", meta={"type": "email", "superseded_by": "x"}),
        _row(4, draft_id="browser", meta={"type": "browser"}),
        _row(5, draft_id="thread", meta={"type": "thread", "task": 9}),
        _row(6, draft_id="app", meta={"type": "app", "slug": "s"}),
        _row(7, draft_id="prog", meta={"type": "progress"}),
        _row(8, draft_id="ok", meta={"type": "email"}),
        _row(9, kind="secret", draft_id="sec-done", meta={"card_id": "x"},
             confirmed=1),
        _row(10, kind="secret", draft_id="sec-open", meta={"card_id": "y"}),
        _row(11, kind="message", body="prose rows never count"),
    ]
    ids = [m["draft_id"] for m in _pending_action_rows(rows)]
    assert ids == ["ok", "sec-open"]


def test_cross_id_supersedes_retires_the_replaced_card():
    """A revision that minted a NEW provider draft names the old id in
    ``supersedes`` — the replaced card must not come back as pending."""
    rows = [
        _row(1, draft_id="old", meta={"type": "email"}),
        _row(2, draft_id="new", meta={"type": "email", "supersedes": ["old"]}),
    ]
    assert [m["draft_id"] for m in _pending_action_rows(rows)] == ["new"]


def test_rows_come_back_oldest_first():
    rows = [
        _row(5, draft_id="b", meta={"type": "email"}),
        _row(2, draft_id="a", meta={"type": "email"}),
    ]
    assert [m["id"] for m in _pending_action_rows(rows)] == [2, 5]


# ------------------------------------------------------ the endpoint, honest

class _FakeOAuthClient:
    def __init__(self, userinfo): self.userinfo = userinfo
    async def authorize_access_token(self, request): return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo): self.userinfo = userinfo
    def create_client(self, name): return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "offscreen.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(app): return TestClient(app, base_url="https://testserver")


@pytest.fixture
def store(app): return app.state.store


def _login(client, app, email="alex@example.com"):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _msg(store, n, **kw):
    kw.setdefault("source", "web")
    kw.setdefault("now", int(time.time()))
    return store.append_vulcan_message(task_number=n, **kw)


def _seed(store, msg="Chase the follow-ups"):
    now = int(time.time())
    n, _ = store.get_or_create_task(
        thread_ts=f"thr-{now}-{msg[:6]}", session_uuid="s", conversation_id="c",
        local_task_id="1", user_message=msg, now=now, task_kind="dm_claude")
    return n


def _bury(store, n, rows=30):
    for i in range(rows):
        _msg(store, n, author="echo", body=f"filler {i}", kind="message")


def test_tail_fetch_carries_the_buried_pending_card(client, app, store):
    """The 3165 shape: an unsent card far above the tail window. The tail
    fetch must return it in pending_cards — no phrasing involved anywhere."""
    _login(client, app)
    n = _seed(store)
    _msg(store, n, author="echo", body="", kind="draft", draft_id="em-1",
         draft_meta_json=json.dumps({"type": "email", "subject": "Follow up"}))
    _bury(store, n)
    j = client.get(f"/api/tasks/{n}?tail=5").json()
    assert j["has_more_before"] is True
    assert "em-1" not in {m.get("draft_id") for m in j["messages"]}
    pend = j["pending_cards"]
    assert [c["draft_id"] for c in pend] == ["em-1"]
    assert pend[0]["draft_meta"]["subject"] == "Follow up"


def test_settled_buried_cards_stay_buried(client, app, store):
    _login(client, app)
    n = _seed(store)
    _msg(store, n, author="echo", body="", kind="draft", draft_id="sent-1",
         draft_meta_json=json.dumps({"type": "email", "sent": True}))
    _msg(store, n, author="echo", body="", kind="draft", draft_id="br-1",
         draft_meta_json=json.dumps({"type": "browser", "run": "r"}))
    _bury(store, n)
    j = client.get(f"/api/tasks/{n}?tail=5").json()
    assert j["pending_cards"] == []


def test_card_inside_the_window_is_not_doubled(client, app, store):
    """A pending card the tail already carries must not ALSO come back in
    pending_cards — the client would render two Send buttons for one draft."""
    _login(client, app)
    n = _seed(store)
    _bury(store, n)
    _msg(store, n, author="echo", body="", kind="draft", draft_id="em-2",
         draft_meta_json=json.dumps({"type": "email"}))
    j = client.get(f"/api/tasks/{n}?tail=5").json()
    assert "em-2" in {m.get("draft_id") for m in j["messages"]}
    assert j["pending_cards"] == []


def test_full_fetch_has_no_pending_cards_section(client, app, store):
    """tail=0 loads every row — the transcript already shows the card, so the
    strip stays empty rather than duplicating it."""
    _login(client, app)
    n = _seed(store)
    _msg(store, n, author="echo", body="", kind="draft", draft_id="em-3",
         draft_meta_json=json.dumps({"type": "email"}))
    _bury(store, n, rows=3)
    j = client.get(f"/api/tasks/{n}").json()
    assert "em-3" in {m.get("draft_id") for m in j["messages"]}
    assert j["pending_cards"] == []


def test_buried_card_whose_newest_row_is_sent_stays_buried(client, app, store):
    _login(client, app)
    n = _seed(store)
    _msg(store, n, author="echo", body="", kind="draft", draft_id="em-4",
         draft_meta_json=json.dumps({"type": "email"}))
    _msg(store, n, author="echo", body="", kind="draft", draft_id="em-4",
         draft_meta_json=json.dumps({"type": "email", "sent": True}))
    _bury(store, n)
    j = client.get(f"/api/tasks/{n}?tail=5").json()
    assert j["pending_cards"] == []


# ------------------------------------------------- scheduled-send dead draft

class SchedStore:
    def __init__(self, detail):
        self.detail = detail
        self.marks = []
        self.notes = []

    def list_due_scheduled_sends(self, now=None):
        return [{"task_number": 7, "draft_id": "AAMkAG-dead",
                 "created_by": "avery@org7.example", "send_at": 1}]

    def get_task(self, tn):
        return {"task_number": tn, "owner_email": "avery@org7.example"}

    def get_vulcan_draft(self, tn, did):
        return {"draft_id": did, "draft_meta_json": "{}"}

    def mark_scheduled_send(self, tn, did, state):
        self.marks.append((tn, did, state))

    def append_vulcan_message(self, **kw):
        self.notes.append(kw)


def _run_poll(monkeypatch, detail):
    store = SchedStore(detail)
    app = types.SimpleNamespace(state=types.SimpleNamespace(store=store))
    monkeypatch.setattr(
        tasks_mod, "_send_task_draft",
        lambda **kw: {"error": "send_failed", "detail": detail, "status": 502},
    )
    poll_scheduled_sends(app)
    return store


def test_dead_draft_cancels_the_schedule_and_tells_the_thread(monkeypatch):
    store = _run_poll(
        monkeypatch,
        "pre-send draft sync failed: 404 ErrorItemNotFound The specified "
        "object was not found in the store.",
    )
    assert store.marks == [(7, "AAMkAG-dead", "canceled")]
    assert len(store.notes) == 1
    assert "canceled the scheduled send" in store.notes[0]["body"]


def test_transient_failure_keeps_retrying(monkeypatch):
    store = _run_poll(monkeypatch, "504 gateway timeout talking to Graph")
    assert store.marks == []  # left pending — the next cycle retries
    assert store.notes == []
