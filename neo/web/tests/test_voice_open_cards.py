"""GET /api/voice/open-cards — "what's waiting on me everywhere" (hands-free).

The owner: voice lists the open cards across ALL of his threads,
numbered, and "go to number 2" opens that thread. What must hold:

 1. ONLY THE REQUESTER'S OWN THREADS. A thread owned by someone else is never
    listed — not even one shared WITH the requester (its cards are the other
    owner's to act on).
 2. Only cards still waiting: sent / browser / superseded rows are dropped by
    the same _card_is_pending rule the task list ring uses.
 3. Settings: the hands-free cross-thread alert toggle defaults ON and stores
    a clean bool.
"""
from __future__ import annotations

import json
import sqlite3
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

from neo.web.routes.api import _voice_owns  # noqa: E402


class _FakeOAuthClient:
    def __init__(self, userinfo): self.userinfo = userinfo
    async def authorize_access_token(self, request): return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo): self.userinfo = userinfo
    def create_client(self, name): return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "voicecards.db"))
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


def _seed(store, msg, owner=None):
    now = int(time.time())
    n, _ = store.get_or_create_task(
        thread_ts=f"thr-{now}-{msg}", session_uuid=f"s-{msg}", conversation_id=f"c-{msg}",
        local_task_id="1", user_message=msg, now=now, task_kind="dm_claude")
    if owner:
        c = sqlite3.connect(str(store.db_path))
        c.execute("UPDATE tasks SET owner_email=? WHERE task_number=?", (owner, n))
        c.commit()
        c.close()
    return n


def _card(store, n, draft_id, **meta):
    meta.setdefault("type", "email")
    _msg(store, n, author="echo", body="", kind="draft", draft_id=draft_id,
         draft_meta_json=json.dumps(meta))


def test_open_cards_401s_when_anonymous(client):
    r = client.get("/api/voice/open-cards", headers={"accept": "application/json"})
    assert r.status_code == 401


def test_open_cards_lists_pending_cards_across_own_threads(client, app, store):
    _login(client, app)
    a = _seed(store, "robin waiver")
    b = _seed(store, "ios app")
    quiet = _seed(store, "nothing open")
    _card(store, a, "e1", to=["robin@example.com"], subject="Waiver")
    _card(store, a, "sent-1", sent=True)
    _card(store, b, "sm1", type="selfmod", branch="selfmod/x-2026-11-18", title="Fix x")
    _card(store, b, "br1", type="browser", run="r")
    _card(store, quiet, "done", sent=True)
    r = client.get("/api/voice/open-cards")
    assert r.status_code == 200, r.text
    by_task = {t["task_number"]: t for t in r.json()["tasks"]}
    assert set(by_task) == {a, b}
    assert [c["draft_id"] for c in by_task[a]["cards"]] == ["e1"]
    assert [c["draft_id"] for c in by_task[b]["cards"]] == ["sm1"]
    assert by_task[a]["cards"][0]["draft_meta"]["subject"] == "Waiver"
    assert by_task[a]["title"]


def test_open_cards_never_lists_another_owners_thread(client, app, store, monkeypatch):
    """Tenant boundary: other people's threads — including one SHARED with
    the requester — never appear, and nothing of their content leaks."""
    import neo.web.flags as flags
    monkeypatch.setattr(flags, "multi_user_enabled", lambda: True)
    _login(client, app, email="alex@example.com")
    mine = _seed(store, "mine", owner="alex@example.com")
    theirs = _seed(store, "theirs", owner="other@example.com")
    shared = _seed(store, "shared", owner="other@example.com")
    try:
        store.share_task(shared, "alex@example.com", shared_by="other@example.com")
    except TypeError:
        store.share_task(shared, "alex@example.com")
    _card(store, mine, "m1", subject="Mine")
    _card(store, theirs, "t1", subject="CONFIDENTIAL-THEIRS")
    _card(store, shared, "s1", subject="CONFIDENTIAL-SHARED")
    r = client.get("/api/voice/open-cards")
    assert r.status_code == 200, r.text
    nums = [t["task_number"] for t in r.json()["tasks"]]
    assert nums == [mine]
    assert "CONFIDENTIAL" not in r.text


def test_voice_owns_rules():
    assert _voice_owns({"owner_email": "a@x.com"}, "a@x.com")
    assert _voice_owns({"owner_email": "A@X.com "}, "a@x.com")
    assert not _voice_owns({"owner_email": "b@x.com"}, "a@x.com")
    # flag off: single tenant
    assert _voice_owns({"owner_email": "b@x.com"}, None)


def test_handsfree_alert_setting_defaults_on_and_round_trips(client, app):
    _login(client, app)
    j = client.get("/api/settings").json()
    assert j["settings"]["handsfree_thread_alerts"] is True
    r = client.patch("/api/settings", json={"handsfree_thread_alerts": 0})
    assert r.status_code == 200, r.text
    assert r.json()["settings"]["handsfree_thread_alerts"] is False
    assert client.get("/api/settings").json()["settings"]["handsfree_thread_alerts"] is False
    r = client.patch("/api/settings", json={"handsfree_thread_alerts": True})
    assert r.json()["settings"]["handsfree_thread_alerts"] is True


def test_dictation_auto_send_setting_defaults_off_and_round_trips(client, app):
    _login(client, app)
    j = client.get("/api/settings").json()
    assert j["settings"]["dictation_auto_send"] is False
    r = client.patch("/api/settings", json={"dictation_auto_send": True})
    assert r.status_code == 200, r.text
    assert r.json()["settings"]["dictation_auto_send"] is True
    assert client.get("/api/settings").json()["settings"]["dictation_auto_send"] is True
    r = client.patch("/api/settings", json={"dictation_auto_send": 0})
    assert r.json()["settings"]["dictation_auto_send"] is False


def test_dictation_keep_listening_setting_defaults_off_round_trips_and_is_independent(client, app):
    # "keep listening after auto-send". Stored on its own; turning
    # auto-send off must NOT clear it (the client ignores it while auto-send
    # is off), and junk is coerced to a clean bool.
    _login(client, app)
    j = client.get("/api/settings").json()
    assert j["settings"]["dictation_keep_listening"] is False
    r = client.patch("/api/settings", json={"dictation_auto_send": True,
                                            "dictation_keep_listening": True})
    assert r.status_code == 200, r.text
    assert r.json()["settings"]["dictation_keep_listening"] is True
    r = client.patch("/api/settings", json={"dictation_auto_send": False})
    s = r.json()["settings"]
    assert s["dictation_auto_send"] is False
    assert s["dictation_keep_listening"] is True
    r = client.patch("/api/settings", json={"dictation_keep_listening": "yes"})
    assert r.json()["settings"]["dictation_keep_listening"] is True
    r = client.patch("/api/settings", json={"dictation_keep_listening": 0})
    assert r.json()["settings"]["dictation_keep_listening"] is False
    assert client.get("/api/settings").json()["settings"]["dictation_keep_listening"] is False


def test_sent_chime_setting_defaults_on_and_round_trips(client, app):
    # Plays a sound when a message sends — ON by default,
    # stored like the other hands-free switches, junk coerced to a bool.
    _login(client, app)
    assert client.get("/api/settings").json()["settings"]["sent_chime"] is True
    r = client.patch("/api/settings", json={"sent_chime": False})
    assert r.status_code == 200, r.text
    assert r.json()["settings"]["sent_chime"] is False
    assert client.get("/api/settings").json()["settings"]["sent_chime"] is False
    r = client.patch("/api/settings", json={"sent_chime": "yes"})
    assert r.json()["settings"]["sent_chime"] is True


def test_collapse_reminders_setting_defaults_on_and_round_trips(client, app):
    # Reminder chips collapse to one line by default.
    _login(client, app)
    assert client.get("/api/settings").json()["settings"]["collapse_reminders"] is True
    r = client.patch("/api/settings", json={"collapse_reminders": False})
    assert r.status_code == 200, r.text
    assert r.json()["settings"]["collapse_reminders"] is False
    assert client.get("/api/settings").json()["settings"]["collapse_reminders"] is False
    r = client.patch("/api/settings", json={"collapse_reminders": 1})
    assert r.json()["settings"]["collapse_reminders"] is True
