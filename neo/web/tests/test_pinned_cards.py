"""Pinned cards: a pin is a pointer the viewer's session re-resolves, never a copy.

The owner: "Can cards have an option to Pin the card, and then it
goes into a right side collapsible dashboard so I can pin cards I want to keep
seeing and don't need to keep scrolling up for them?"

What these tests pin down, in the order the mistakes would hurt:

 1. ACCESS IS CHECKED ON THE TARGET, EVERY READ. A pin stored while a task was
    readable must stop rendering that task's title and content the moment the
    viewer loses access — the stored list is layout, never an authorization.
 2. NOTHING IS COPIED. GET /api/pins resolves each pointer to the card's
    NEWEST row at read time, so a re-emitted card shows its live revision and
    a settled card honestly shows settled — pins never go stale-but-plausible.
 3. THE STORED SHAPE IS VALIDATED. Junk pins are dropped at write time, duped
    pointers collapse, and the list is capped, so the dock can't be wedged by
    a malformed settings write.
"""
from __future__ import annotations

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
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com,other@example.com")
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


def _seed(store, msg="Order the sample kit"):
    now = int(time.time())
    n, _ = store.get_or_create_task(
        thread_ts=f"thr-{now}-{msg[:6]}", session_uuid="s", conversation_id="c",
        local_task_id="1", user_message=msg, now=now, task_kind="dm_claude")
    return n


def _steal_task(store, n, new_owner="someone-else@example.com"):
    import sqlite3
    c = sqlite3.connect(str(store.db_path))
    c.execute("UPDATE tasks SET owner_email=? WHERE task_number=?", (new_owner, n))
    c.commit()
    c.close()


# --------------------------------------------------------------------------
# The endpoints
# --------------------------------------------------------------------------

def test_pins_401_when_anonymous(client, store):
    assert client.get("/api/pins", headers={"accept": "application/json"}).status_code == 401
    assert client.post("/api/pins", json={"task": 1, "card_id": "x"}).status_code == 401


def test_pin_then_list_resolves_the_live_newest_row(client, app, store):
    """Pin, re-emit the card, list: the dock shows the REVISED card — the
    pointer resolves at read time, nothing was copied at pin time."""
    _login(client, app)
    n = _seed(store)
    _msg(store, n, author="echo", body="", kind="draft", draft_id="cart-1",
         draft_meta_json=json.dumps({"type": "cart", "total": "$10"}))
    r = client.post("/api/pins", json={"task": n, "card_id": "cart-1"})
    assert r.status_code == 200, r.text
    # the card is revised AFTER the pin
    _msg(store, n, author="echo", body="", kind="draft", draft_id="cart-1",
         draft_meta_json=json.dumps({"type": "cart", "total": "$25"}))
    j = client.get("/api/pins").json()
    assert len(j["pins"]) == 1
    p = j["pins"][0]
    assert p["available"] is True
    assert p["task"] == n
    assert p["url"] == f"/app/tasks/{n}"
    assert p["message"]["draft_meta"]["total"] == "$25"


def test_settled_cards_stay_pinned_and_say_so(client, app, store):
    """Unlike the thread card's pending list, a pinned sent email still
    renders — with its live sent state — because 'keep showing me this'
    is the whole point of a pin."""
    _login(client, app)
    n = _seed(store)
    _msg(store, n, author="echo", body="", kind="draft", draft_id="mail-1",
         draft_meta_json=json.dumps({"type": "email", "subject": "Quote"}))
    client.post("/api/pins", json={"task": n, "card_id": "mail-1"})
    _msg(store, n, author="echo", body="", kind="draft", draft_id="mail-1",
         draft_meta_json=json.dumps({"type": "email", "subject": "Quote", "sent": True}))
    j = client.get("/api/pins").json()
    assert j["pins"][0]["available"] is True
    assert j["pins"][0]["message"]["draft_meta"]["sent"] is True


def test_pinning_needs_a_real_card_and_a_real_body(client, app, store):
    _login(client, app)
    n = _seed(store)
    assert client.post("/api/pins", json={"task": n, "card_id": "ghost"}).status_code == 404
    assert client.post("/api/pins", json={"card_id": "x"}).status_code == 400
    assert client.post("/api/pins", json={"task": n}).status_code == 400


def test_pinning_someone_elses_task_is_refused(client, app, store, monkeypatch):
    import neo.web.flags as flags
    monkeypatch.setattr(flags, "multi_user_enabled", lambda: True)
    _login(client, app)
    n = _seed(store)
    _msg(store, n, author="echo", body="", kind="draft", draft_id="d1",
         draft_meta_json=json.dumps({"type": "cart"}))
    _steal_task(store, n)
    r = client.post("/api/pins", json={"task": n, "card_id": "d1"})
    assert r.status_code == 404


def test_lost_access_hides_the_pin_content_not_just_the_card(client, app, store, monkeypatch):
    """The stored pin is layout, never authorization: when the task stops
    being readable, the dock gets the bare pointer — no title, no meta."""
    import neo.web.flags as flags
    monkeypatch.setattr(flags, "multi_user_enabled", lambda: True)
    _login(client, app)
    n = _seed(store, msg="Confidential renewal plan")
    _msg(store, n, author="echo", body="", kind="draft", draft_id="d1",
         draft_meta_json=json.dumps({"type": "email", "subject": "secret-subject"}))
    r = client.post("/api/pins", json={"task": n, "card_id": "d1"})
    assert r.status_code == 200
    _steal_task(store, n)
    r = client.get("/api/pins")
    j = r.json()
    assert len(j["pins"]) == 1
    assert j["pins"][0]["available"] is False
    assert j["pins"][0]["message"] is None
    assert j["pins"][0]["title"] == f"Task {n}"
    assert "secret-subject" not in r.text
    assert "Confidential" not in r.text


def test_remove_pin(client, app, store):
    _login(client, app)
    n = _seed(store)
    _msg(store, n, author="echo", body="", kind="draft", draft_id="d1",
         draft_meta_json=json.dumps({"type": "cart"}))
    client.post("/api/pins", json={"task": n, "card_id": "d1"})
    r = client.post("/api/pins/remove", json={"task": n, "card_id": "d1"})
    assert r.status_code == 200
    assert r.json()["pinned_cards"] == []
    assert client.get("/api/pins").json()["pins"] == []


def test_action_confirm_cards_pin_by_action_id(client, app, store):
    _login(client, app)
    n = _seed(store)
    _msg(store, n, author="echo", body="Restart the sync?", kind="action_confirm",
         action_id="act-9", draft_meta_json=json.dumps({}))
    r = client.post("/api/pins", json={"task": n, "card_id": "act-9"})
    assert r.status_code == 200, r.text
    j = client.get("/api/pins").json()
    assert j["pins"][0]["available"] is True
    assert j["pins"][0]["message"]["kind"] == "action_confirm"


# --------------------------------------------------------------------------
# The stored shape (settings validation)
# --------------------------------------------------------------------------

def test_settings_write_drops_junk_dedupes_and_caps(store):
    base = store._base if hasattr(store, "_base") else store
    now = int(time.time())
    raw = (
        [{"task": 1, "card_id": "a"}, {"task": 1, "card_id": "a"},  # dupe
         {"task": 0, "card_id": "x"},                                # bad task
         {"task": 2, "card_id": ""},                                 # bad id
         "junk", {"task": "3", "card_id": "c", "kind": "draft"}]
        + [{"task": 100 + i, "card_id": f"p{i}"} for i in range(40)]  # overflow
    )
    merged = base.set_user_settings("alex@example.com", {"pinned_cards": raw}, now=now)
    pins = merged["pinned_cards"]
    keys = [(p["task"], p["card_id"]) for p in pins]
    assert (1, "a") in keys and (3, "c") in keys
    assert len(keys) == len(set(keys))
    assert len(pins) <= 30
    # None resets
    merged = base.set_user_settings("alex@example.com", {"pinned_cards": None}, now=now)
    assert merged["pinned_cards"] is None


# --------------------------------------------------------------------------
# Pop-out / pop-back-in (a card pops out into its own window; popped back
# in, it goes to the top of the tray)
# --------------------------------------------------------------------------

def test_popout_card_endpoint_resolves_newest_row(client, app, store):
    _login(client, app)
    n = _seed(store)
    _msg(store, n, author="echo", body="", kind="draft", draft_id="bw-1",
         draft_meta_json=json.dumps({"type": "browser", "run": "a"}))
    _msg(store, n, author="echo", body="", kind="draft", draft_id="bw-1",
         draft_meta_json=json.dumps({"type": "browser", "run": "b"}))
    r = client.get(f"/api/tasks/{n}/cards/bw-1")
    assert r.status_code == 200, r.text
    assert r.json()["message"]["draft_meta"]["run"] == "b"
    assert client.get(f"/api/tasks/{n}/cards/ghost").status_code == 404


def test_popout_card_endpoint_checks_access(client, app, store, monkeypatch):
    import neo.web.flags as flags
    monkeypatch.setattr(flags, "multi_user_enabled", lambda: True)
    _login(client, app)
    n = _seed(store, msg="Private browser run")
    _msg(store, n, author="echo", body="", kind="draft", draft_id="bw-1",
         draft_meta_json=json.dumps({"type": "browser", "run": "secret-run"}))
    _steal_task(store, n)
    r = client.get(f"/api/tasks/{n}/cards/bw-1")
    assert r.status_code == 404
    assert "secret-run" not in r.text


def test_popout_card_endpoint_401_when_anonymous(client):
    r = client.get("/api/tasks/1/cards/x", headers={"accept": "application/json"})
    assert r.status_code == 401


def test_pop_back_in_lands_at_the_top_of_the_tray(client, app, store):
    """Re-pinning an already-pinned card MOVES it to the top: that is what
    'pop it back in' does, so the server order is the tray order."""
    _login(client, app)
    n = _seed(store)
    for cid in ("a", "b"):
        _msg(store, n, author="echo", body="", kind="draft", draft_id=cid,
             draft_meta_json=json.dumps({"type": "browser"}))
    client.post("/api/pins", json={"task": n, "card_id": "a"})
    client.post("/api/pins", json={"task": n, "card_id": "b"})
    assert [p["card_id"] for p in client.get("/api/pins").json()["pins"]] == ["b", "a"]
    client.post("/api/pins", json={"task": n, "card_id": "a"})
    assert [p["card_id"] for p in client.get("/api/pins").json()["pins"]] == ["a", "b"]


# --------------------------------------------------------------------------
# Pin anything: any chat message, and the
# thread's right-pane browser so a reload / Back can reopen it.
# --------------------------------------------------------------------------

def _row_id(r):
    return r if isinstance(r, int) else (r.get("id") if isinstance(r, dict) else r[0])


def test_a_plain_message_pins_by_row_id_and_lists_its_body(client, app, store):
    _login(client, app)
    n = _seed(store)
    rid = _row_id(_msg(store, n, author="echo", body="The tunnel URL is X", kind="message"))
    r = client.post("/api/pins", json={"task": n, "card_id": f"msg:{rid}"})
    assert r.status_code == 200, r.text
    p = client.get("/api/pins").json()["pins"][0]
    assert p["available"] is True
    assert p["message"]["body"] == "The tunnel URL is X"


def test_msg_pointer_never_resolves_a_card_row_or_junk(client, app, store):
    """msg:<id> means ONE plain message: a draft row's id is not a message
    pin, and a non-numeric / missing id is a 404, never a crash."""
    _login(client, app)
    n = _seed(store)
    did = _row_id(_msg(store, n, author="echo", body="", kind="draft", draft_id="d1",
                       draft_meta_json=json.dumps({"type": "cart"})))
    assert client.post("/api/pins", json={"task": n, "card_id": f"msg:{did}"}).status_code == 404
    assert client.post("/api/pins", json={"task": n, "card_id": "msg:abc"}).status_code == 404
    assert client.post("/api/pins", json={"task": n, "card_id": "msg:999999"}).status_code == 404


def test_message_pin_hides_content_after_access_is_lost(client, app, store, monkeypatch):
    import neo.web.flags as flags
    monkeypatch.setattr(flags, "multi_user_enabled", lambda: True)
    _login(client, app)
    n = _seed(store)
    rid = _row_id(_msg(store, n, author="echo", body="private-body-text", kind="message"))
    assert client.post("/api/pins", json={"task": n, "card_id": f"msg:{rid}"}).status_code == 200
    _steal_task(store, n)
    r = client.get("/api/pins")
    assert r.json()["pins"][0]["available"] is False
    assert "private-body-text" not in r.text


def test_browser_pane_pins_with_its_url_and_reopens_from_the_list(client, app, store):
    _login(client, app)
    n = _seed(store)
    r = client.post("/api/pins", json={"task": n, "card_id": "pane",
                                       "url": "https://windows.cloud.microsoft/",
                                       "platform": "web", "runtime": "desktop"})
    assert r.status_code == 200, r.text
    # Re-opening a different page replaces the one pane pin, never stacks.
    client.post("/api/pins", json={"task": n, "card_id": "pane",
                                   "url": "https://example.com/two"})
    pins = client.get("/api/pins").json()["pins"]
    assert len(pins) == 1
    assert pins[0]["available"] is True
    assert pins[0]["pane"] == {"url": "https://example.com/two"}


def test_browser_pane_pin_refuses_a_non_http_url(client, app, store):
    _login(client, app)
    n = _seed(store)
    for bad in ("", "javascript:alert(1)", "file:///etc/passwd"):
        r = client.post("/api/pins", json={"task": n, "card_id": "pane", "url": bad})
        assert r.status_code == 400, bad
    assert client.get("/api/pins").json()["pins"] == []


def test_browser_pane_pin_on_someone_elses_task_is_refused(client, app, store, monkeypatch):
    import neo.web.flags as flags
    monkeypatch.setattr(flags, "multi_user_enabled", lambda: True)
    _login(client, app)
    n = _seed(store)
    _steal_task(store, n)
    r = client.post("/api/pins", json={"task": n, "card_id": "pane", "url": "https://x.com/"})
    assert r.status_code == 404
