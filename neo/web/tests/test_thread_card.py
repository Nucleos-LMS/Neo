"""The hub 'thread' card: one other thread, shown and answerable from here.

the super admin, running a hub thread over a dozen live ones: *"a response
card that shows the last thread from Neo, clicking on it to open that thread
directly. If it does have any cards, it shows it with that last message too.
And then leaves a response field for me to do a next step."*

What these tests pin down, in the order the mistakes would hurt:

 1. ACCESS IS CHECKED ON THE TARGET, EVERY TIME. The card is a pointer, so a
    hub thread you can read must never become a way to read a thread you
    cannot. The endpoint re-runs _can_access against the TARGET task.
 2. NOTHING IS COPIED. The card meta carries a task number; the title and
    status are filled from the store at ingest, and the content is fetched at
    render. A digest that pastes another thread's text goes stale silently.
 3. SETTLED CARDS DON'T COME BACK. A sent draft, a dismissed card, a confirmed
    action and a browser player are not things awaiting a person; surfacing
    them would make the hub permanently and falsely "needs you".
"""
from __future__ import annotations

from neo.core.legacy_names import LEGACY_PRIMARY_AUTHOR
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

from neo.web.routes.api import _card_is_pending  # noqa: E402
from neo.web.routes.tasks import _fill_thread_card  # noqa: E402
from neo.core.claude_tools import parse_draft_cards  # noqa: E402


# --------------------------------------------------------------------------
# 1. The marker: a thread card is self-contained, so its id is derivable
# --------------------------------------------------------------------------

def test_thread_marker_gets_an_id_from_its_target():
    """Unlike an email card there is no provider draft to borrow an id from,
    so a thread card with no draft_id must still parse (it points at a task)."""
    text = 'Board:\n[DRAFT_CARD: {"type":"thread","task":3094,"note":"swap the blocked item"}]\n'
    clean, drafts = parse_draft_cards(text)
    assert len(drafts) == 1
    assert drafts[0]["draft_id"] == "thread-3094"
    assert "[DRAFT_CARD:" not in clean


def test_thread_marker_without_a_task_is_refused():
    """No target means nothing to render — leave the marker visible rather
    than persisting a card that can only ever show an error."""
    _clean, drafts = parse_draft_cards('[DRAFT_CARD: {"type":"thread","note":"x"}]')
    assert drafts == []


def test_explicit_draft_id_is_respected():
    _c, drafts = parse_draft_cards(
        '[DRAFT_CARD: {"type":"thread","task":77,"draft_id":"thread-77"}]')
    assert drafts[0]["draft_id"] == "thread-77"


def test_thread_marker_with_hash_string_task_is_coerced():
    """"#3094" is unambiguous — coerce it to the int rather than dropping a
    card the model clearly meant (the string form is how humans write it)."""
    _c, drafts = parse_draft_cards(
        '[DRAFT_CARD: {"type":"thread","task":"#3094","draft_id":"thread-3094"}]')
    assert len(drafts) == 1
    assert drafts[0]["task"] == 3094
    assert drafts[0]["draft_id"] == "thread-3094"


def test_thread_marker_with_junk_task_stays_visible_even_with_a_draft_id():
    """A draft_id used to sneak an unrenderable card past the gate: the task
    was unparsable, so the card persisted and rendered nothing. The marker
    must stay in the reply instead — visible beats silently swallowed."""
    text = '[DRAFT_CARD: {"type":"thread","task":"the projector one","draft_id":"thread-x"}]'
    clean, drafts = parse_draft_cards(text)
    assert drafts == []
    assert "[DRAFT_CARD:" in clean


# --------------------------------------------------------------------------
# 2. Ingest fill: the system owns the header, the model owns the note
# --------------------------------------------------------------------------

class _FakeStore:
    def __init__(self, task, shared_with=()):
        self._task = task
        self._shared = {str(e).strip().lower() for e in shared_with}

    def get_task(self, n): return self._task if self._task else None

    def task_shared_with(self, n, email):
        return str(email or "").strip().lower() in self._shared


def test_ingest_fills_title_and_status_from_the_store():
    d = {"type": "thread", "task": 42, "note": "approve & ship",
         "title": "whatever the model guessed"}
    _fill_thread_card(_FakeStore({"title": "Projector", "status": "done"}), d)
    assert d["title"] == "Projector"      # store wins over the model's guess
    assert d["status"] == "done"
    assert d["draft_id"] == "thread-42"
    assert d["note"] == "approve & ship"   # the one field the model owns


def test_ingest_survives_a_missing_task():
    """A card for a task that no longer exists still renders as a pointer."""
    d = {"type": "thread", "task": 999, "title": "Gone"}
    _fill_thread_card(_FakeStore(None), d)
    assert d["draft_id"] == "thread-999"
    assert d["title"] == "Gone"


def test_ingest_ignores_a_card_with_no_target():
    d = {"type": "thread", "note": "nothing to point at"}
    _fill_thread_card(_FakeStore({"title": "x"}), d)
    assert "draft_id" not in d


def test_ingest_coerces_a_hash_string_task():
    d = {"type": "thread", "task": "#42"}
    _fill_thread_card(_FakeStore({"title": "Projector", "status": "open"}), d)
    assert d["task"] == 42
    assert d["draft_id"] == "thread-42"


def test_ingest_does_not_leak_another_users_title():
    """TENANT BOUNDARY: the meta is served to whoever can see the HUB. A card
    in B's hub pointing at A's task must not carry A's title/status — and the
    absence of a real title must not become an existence oracle either."""
    target = {"title": "Acme acquisition — CONFIDENTIAL", "status": "open",
              "owner_email": "a@example.com"}
    d = {"type": "thread", "task": 7, "note": "next step"}
    _fill_thread_card(_FakeStore(target), d,
                      {"owner_email": "b@example.com"})
    assert "title" not in d
    assert "status" not in d
    # ...but the pointer itself is intact: the card still renders as a link.
    assert d["task"] == 7
    assert d["draft_id"] == "thread-7"


def test_ingest_fills_title_for_a_task_shared_with_the_hub_owner():
    target = {"title": "Shared plan", "status": "open",
              "owner_email": "a@example.com"}
    d = {"type": "thread", "task": 7}
    _fill_thread_card(_FakeStore(target, shared_with=["b@example.com"]), d,
                      {"owner_email": "b@example.com"})
    assert d["title"] == "Shared plan"
    assert d["status"] == "open"


def test_ingest_fills_title_for_the_hub_owners_own_task():
    target = {"title": "Mine", "status": "done", "owner_email": "b@example.com"}
    d = {"type": "thread", "task": 9}
    _fill_thread_card(_FakeStore(target), d, {"owner_email": "B@example.com"})
    assert d["title"] == "Mine"
    assert d["status"] == "done"


# --- navigation cards: the Go button / auto-click is server-vouched -------

def test_navigate_is_kept_for_the_hub_owners_own_task():
    d = {"type": "thread", "task": 9, "navigate": True}
    _fill_thread_card(_FakeStore({"title": "Mine", "owner_email": "b@example.com"}), d,
                      {"owner_email": "b@example.com"})
    assert d["navigate"] is True


def test_navigate_is_kept_for_a_task_shared_with_the_hub_owner():
    d = {"type": "thread", "task": 7, "navigate": "true"}
    _fill_thread_card(_FakeStore({"title": "S", "owner_email": "a@example.com"},
                                 shared_with=["b@example.com"]), d,
                      {"owner_email": "b@example.com"})
    assert d["navigate"] is True   # coerced to a real boolean


def test_navigate_is_stripped_for_another_owners_task():
    """TENANT BOUNDARY: the model's word never points a Go button (or a
    hands-free auto-click) at a task the hub's owner cannot read."""
    d = {"type": "thread", "task": 7, "navigate": True}
    _fill_thread_card(_FakeStore({"title": "Secret", "owner_email": "a@example.com"}), d,
                      {"owner_email": "b@example.com"})
    assert "navigate" not in d
    assert d["task"] == 7          # still a plain pointer


def test_navigate_is_stripped_for_a_missing_task():
    d = {"type": "thread", "task": 999, "navigate": True}
    _fill_thread_card(_FakeStore(None), d, {"owner_email": "b@example.com"})
    assert "navigate" not in d


def test_navigate_is_stripped_when_the_hub_has_no_owner():
    d = {"type": "thread", "task": 9, "navigate": True}
    _fill_thread_card(_FakeStore({"title": "Legacy"}), d, {})
    assert "navigate" not in d


def test_navigate_false_stays_off():
    d = {"type": "thread", "task": 9, "navigate": False}
    _fill_thread_card(_FakeStore({"title": "Mine", "owner_email": "b@example.com"}), d,
                      {"owner_email": "b@example.com"})
    assert "navigate" not in d


def test_navigate_survives_the_marker_parser():
    _c, drafts = parse_draft_cards(
        '[DRAFT_CARD: {"type":"thread","task":3741,"navigate":true,"note":"Opening it"}]')
    assert drafts[0]["navigate"] is True
    assert drafts[0]["draft_id"] == "thread-3741"


# --------------------------------------------------------------------------
# 3. Which cards still want a human
# --------------------------------------------------------------------------

@pytest.mark.parametrize("kind,meta,confirmed", [
    ("draft", {"type": "email"}, 0),
    ("draft", {"type": "selfmod", "branch": "selfmod/x"}, 0),
    ("draft", {"type": "cart", "items": []}, 0),
    ("connect", {"slug": "readai"}, 0),
    ("secret", {"card_id": "acme-login"}, 0),
    ("action_confirm", {}, 0),
])
def test_open_cards_are_pending(kind, meta, confirmed):
    assert _card_is_pending(kind, meta, confirmed)


@pytest.mark.parametrize("kind,meta,confirmed", [
    ("draft", {"type": "email", "sent": True}, 0),
    ("draft", {"type": "email", "dismissed": True}, 0),
    ("draft", {"type": "email", "superseded_by": "other-id"}, 0),
    ("draft", {"type": "cart", "status": "ordered"}, 0),
    ("draft", {"type": "cart", "status": "cancelled"}, 0),
    # A browser run is a player, not an approval — it never "awaits" anyone.
    ("draft", {"type": "browser", "run": "r1"}, 0),
    # A nested thread card is a pointer, not an ask — surfacing it inside
    # another thread card would render a phantom draft with a Send button.
    ("draft", {"type": "thread", "task": 3094}, 0),
    # A booked schedule card stamps `booked`, not `sent`.
    ("draft", {"type": "schedule", "booked": {"event_id": "e1"}}, 0),
    ("action_confirm", {}, 1),
    ("secret", {"card_id": "x"}, 1),
])
def test_settled_cards_are_not_pending(kind, meta, confirmed):
    assert not _card_is_pending(kind, meta, confirmed)


# --------------------------------------------------------------------------
# 4. The endpoint, end to end
# --------------------------------------------------------------------------

class _FakeOAuthClient:
    def __init__(self, userinfo): self.userinfo = userinfo
    async def authorize_access_token(self, request): return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo): self.userinfo = userinfo
    def create_client(self, name): return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "threadcard.db"))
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
    """append_vulcan_message is keyword-only and wants source + now."""
    kw.setdefault("source", "web")
    kw.setdefault("now", int(time.time()))
    return store.append_vulcan_message(task_number=n, **kw)


def _seed(store, msg="Order the sample kit"):
    now = int(time.time())
    n, _ = store.get_or_create_task(
        thread_ts=f"thr-{now}-{msg[:6]}", session_uuid="s", conversation_id="c",
        local_task_id="1", user_message=msg, now=now, task_kind="dm_claude")
    return n


def test_threadcard_401s_when_anonymous(client, store):
    n = _seed(store)
    r = client.get(f"/api/tasks/{n}/threadcard", headers={"accept": "application/json"})
    assert r.status_code == 401


def test_threadcard_returns_last_echo_message_and_open_cards(client, app, store):
    _login(client, app)
    n = _seed(store)
    _msg(store, n, author=LEGACY_PRIMARY_AUTHOR, body="order it", kind="message")
    _msg(store, n, author="echo", body="In your cart.", kind="message")
    _msg(store, n, author="echo", body="", kind="draft", draft_id="cart-1",
        draft_meta_json=json.dumps({"type": "cart", "merchant": "Amazon"}))
    _msg(store, n, author="echo", body="", kind="draft", draft_id="sent-1",
        draft_meta_json=json.dumps({"type": "email", "sent": True}))
    _msg(store, n, author="echo", body="", kind="draft", draft_id="browser-1",
        draft_meta_json=json.dumps({"type": "browser", "run": "r"}))

    r = client.get(f"/api/tasks/{n}/threadcard", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["ok"] is True
    assert j["task_number"] == n
    assert j["url"] == f"/app/tasks/{n}"
    # the LAST ECHO prose, not the user's last line
    assert j["last"]["body"] == "In your cart."
    ids = {c["draft_id"] for c in j["cards"]}
    assert ids == {"cart-1"}, ids       # sent + browser excluded


def test_threadcard_shows_newest_row_per_draft_id(client, app, store):
    """A re-emitted card supersedes its earlier row — the hub must show the
    live one, and exactly one of it."""
    _login(client, app)
    n = _seed(store)
    _msg(store, n, author="echo", body="", kind="draft", draft_id="d1",
                                draft_meta_json=json.dumps({"type": "cart", "total": "$10"}))
    _msg(store, n, author="echo", body="", kind="draft", draft_id="d1",
                                draft_meta_json=json.dumps({"type": "cart", "total": "$25"}))
    j = client.get(f"/api/tasks/{n}/threadcard").json()
    assert len(j["cards"]) == 1
    assert j["cards"][0]["draft_meta"]["total"] == "$25"


def test_threadcard_refuses_a_task_the_viewer_cannot_read(client, app, store, monkeypatch):
    """The whole point of the pointer design: being able to see the HUB must
    not grant read on a thread the hub merely names."""
    import neo.web.flags as flags
    monkeypatch.setattr(flags, "multi_user_enabled", lambda: True)
    _login(client, app, email="alex@example.com")
    n = _seed(store)
    import sqlite3
    c = sqlite3.connect(str(store.db_path))
    c.execute("UPDATE tasks SET owner_email=? WHERE task_number=?",
              ("someone-else@example.com", n))
    c.commit()
    c.close()
    _msg(store, n, author="echo", body="secret", kind="message")
    r = client.get(f"/api/tasks/{n}/threadcard", headers={"accept": "application/json"})
    assert r.status_code == 404
    assert "secret" not in r.text


def test_threadcard_handles_a_thread_with_no_echo_reply_yet(client, app, store):
    _login(client, app)
    n = _seed(store)
    _msg(store, n, author=LEGACY_PRIMARY_AUTHOR, body="just asked", kind="message")
    j = client.get(f"/api/tasks/{n}/threadcard").json()
    assert j["ok"] is True
    assert j["last"]["body"] == "just asked"
    assert j["cards"] == []


# ---------------------------------------------------------------------------
# Conversation tail + live working beat (the super admin: a reply sent from
# the hub card must stay visible in the card, with the thread's thinking
# status and Neo's answers following it).
# ---------------------------------------------------------------------------

def test_threadcard_tail_keeps_replies_after_echos_message(client, app, store):
    _login(client, app)
    n = _seed(store)
    _msg(store, n, author="alex@example.com", body="first ask", kind="message")
    _msg(store, n, author="echo", body="Here's the status.", kind="message")
    _msg(store, n, author="alex@example.com", body="great, make the update", kind="message")
    j = client.get(f"/api/tasks/{n}/threadcard").json()
    # `last` keeps its old meaning (latest ECHO prose) for old bundles…
    assert j["last"]["body"] == "Here's the status."
    # …and the tail carries the exchange since Neo last spoke.
    assert [m["body"] for m in j["tail"]] == ["Here's the status.", "great, make the update"]
    assert j["tail"][0]["is_owner"] is False
    assert j["tail"][1]["is_owner"] is True


def test_threadcard_tail_rolls_forward_when_echo_answers(client, app, store):
    """Neo's answer becomes the tail's head; the reply it answered rolls off —
    the card is a status, not a transcript."""
    _login(client, app)
    n = _seed(store)
    _msg(store, n, author="echo", body="In your cart.", kind="message")
    _msg(store, n, author="alex@example.com", body="swap the brand", kind="message")
    _msg(store, n, author="echo", body="Swapped.", kind="message")
    j = client.get(f"/api/tasks/{n}/threadcard").json()
    assert [m["body"] for m in j["tail"]] == ["Swapped."]


def test_threadcard_tail_skips_reminder_pings(client, app, store):
    _login(client, app)
    n = _seed(store)
    _msg(store, n, author="echo", body="Done for now.", kind="message")
    _msg(store, n, author="reminder", body="⏰ Reminder: sweep", kind="message")
    _msg(store, n, author="alex@example.com", body="one more thing", kind="message")
    j = client.get(f"/api/tasks/{n}/threadcard").json()
    assert [m["body"] for m in j["tail"]] == ["Done for now.", "one more thing"]


def test_threadcard_tail_without_echo_prose_shows_the_ask(client, app, store):
    _login(client, app)
    n = _seed(store)
    _msg(store, n, author="alex@example.com", body="just asked", kind="message")
    j = client.get(f"/api/tasks/{n}/threadcard").json()
    assert [m["body"] for m in j["tail"]] == ["just asked"]


def test_threadcard_surfaces_working_beat_only_while_live(client, app, store):
    _login(client, app)
    n = _seed(store)  # fresh task: status pending + last_active_at now => live
    _msg(store, n, author="alex@example.com", body="go", kind="message")
    _msg(store, n, author="echo", body="⏳ Working — using Bash", kind="progress")
    j = client.get(f"/api/tasks/{n}/threadcard").json()
    assert j["is_live"] is True
    assert j["working"] == "⏳ Working — using Bash"
    # Progress rows never leak into the tail.
    assert [m["body"] for m in j["tail"]] == ["go"]

    # A thread that is no longer active must not show a stale beat.
    import sqlite3
    c = sqlite3.connect(str(store.db_path))
    c.execute("UPDATE tasks SET last_active_at=0 WHERE task_number=?", (n,))
    c.commit(); c.close()
    j2 = client.get(f"/api/tasks/{n}/threadcard").json()
    assert j2["is_live"] is False
    assert j2["working"] is None


def test_threadcard_working_beat_older_than_last_message_is_not_thinking(client, app, store):
    """A finished turn leaves progress rows BEHIND its final message — those
    are history, not a live thinking status."""
    _login(client, app)
    n = _seed(store)
    _msg(store, n, author="echo", body="⏳ Working — using Bash", kind="progress")
    _msg(store, n, author="echo", body="All done.", kind="message")
    j = client.get(f"/api/tasks/{n}/threadcard").json()
    assert j["working"] is None
    assert [m["body"] for m in j["tail"]] == ["All done."]
