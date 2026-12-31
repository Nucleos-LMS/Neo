"""Neo's quick reactions (neo/core/quick_react.py): the instant
emoji ack on a posted message, the react-back on a person's reaction, and
reactions folded into the next turn's prompt."""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

from neo.core import quick_react as qr  # noqa: E402


# ---------------------------------------------------------------- pure logic

@pytest.mark.parametrize("text,emoji", [
    ("thanks!", "🙏"), ("Thank you so much", "🙏"), ("ty", "🙏"),
    ("lol", "😂"), ("hahaha", "😂"),
    ("it shipped!", "🎉"), ("we won it!!", "🎉"),
    ("perfect", "🙌"), ("love it", "🙌"),
    ("sounds good", "👍"), ("ok", "👍"),
])
def test_rule_ack_obvious_cases(text, emoji):
    assert qr.rule_ack(text) == emoji


@pytest.mark.parametrize("text", [
    "thanks, now also pull the Q3 numbers",   # a request, not a thank-you
    "draft a reply to Jim",
    "the site is down",                       # left to the model
    "",
    "ok " * 40,                               # long: never the rule path
])
def test_rule_ack_has_no_opinion(text):
    assert qr.rule_ack(text) is None


def test_model_ack_only_accepts_allowed_emoji():
    assert qr.model_ack("site down!", complete_json=lambda *a, **k: {"emoji": "👀"}) == "👀"
    assert qr.model_ack("x", complete_json=lambda *a, **k: {"emoji": "🍆"}) is None
    assert qr.model_ack("x", complete_json=lambda *a, **k: {"emoji": None}) is None
    assert qr.model_ack("x", complete_json=lambda *a, **k: '{"emoji": "🔥"}') == "🔥"
    assert qr.model_ack("x", complete_json=lambda *a, **k: None) is None

    def boom(*a, **k):
        raise RuntimeError("network")
    assert qr.model_ack("x", complete_json=boom) is None


def test_kill_switch(monkeypatch):
    monkeypatch.setenv("NEO_QUICK_REACT", "0")
    assert qr.enabled() is False
    monkeypatch.setenv("NEO_QUICK_REACT", "1")
    assert qr.enabled() is True


# ---------------------------------------------------------------- app fixtures

class _FakeOAuthClient:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    def create_client(self, name):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "qr.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("NEO_QUICK_REACT", "1")
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


@pytest.fixture
def store(app):
    return app.state.store


@pytest.fixture
def fake_runner(monkeypatch):
    import neo.web.routes.tasks as tasks_mod
    calls: dict = {}

    class _R:
        final_text = "Done."
        error = None

    class _Runner:
        @staticmethod
        def run_claude(**kw):
            calls.update(kw)
            return _R()

        @staticmethod
        def run(**kw):
            calls.update(kw)
            return _R()

    monkeypatch.setattr(tasks_mod, "_runner_module", lambda: _Runner())
    monkeypatch.setattr(tasks_mod, "_COMPOSER_RUN_SYNC", True)
    return calls


@pytest.fixture
def sync_threads(monkeypatch):
    """Run the quick-react daemon threads inline so assertions are
    deterministic."""
    import neo.web.routes.api as api_mod

    class _Inline:
        def __init__(self, target=None, args=(), kwargs=None, **_):
            self._t, self._a, self._k = target, args, kwargs or {}

        def start(self):
            if self._t in (qr.ack_in_background, qr.react_back_in_background):
                self._t(*self._a, **self._k)
            else:
                threading.Thread(target=self._t, args=self._a,
                                 kwargs=self._k, daemon=True).start()

    class _ThreadingShim:
        Thread = _Inline

        def __getattr__(self, n):
            return getattr(threading, n)

    monkeypatch.setattr(api_mod, "threading", _ThreadingShim())


def _login(client, app, email="alex@example.com"):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Alex"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


_n = 0


def _seed(store):
    global _n
    _n += 1
    now = int(time.time()) - 100
    number, _ = store.get_or_create_task(
        thread_ts=f"qr-{now}-{_n}", session_uuid="s", conversation_id=f"c{_n}",
        local_task_id="1", user_message="hi", now=now, task_kind="dm_claude",
    )
    store.append_vulcan_message(task_number=number, author="alex@example.com",
                                source="vulcan", body="hi", now=now)
    mid = store.append_vulcan_message(task_number=number, author="echo",
                                      source="vulcan", body="Here is the Q3 summary",
                                      now=now + 1)
    return number, mid


def _neo_emojis(store, mid):
    rows = store.get_reactions_for_messages([mid]).get(mid, [])
    return [r["emoji"] for r in rows if "echo" in r["reactors"]]


# ---------------------------------------------------------------- the ack

def test_rule_ack_lands_and_rides_back_on_the_post(client, app, store, fake_runner,
                                                   sync_threads, monkeypatch):
    monkeypatch.setattr(qr, "_default_json",
                        lambda *a, **k: pytest.fail("rule path must not call the model"))
    _login(client, app)
    n, _ = _seed(store)
    r = client.post(f"/api/tasks/{n}/messages", json={"body": "thanks!"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["neo_reaction"] == {"message_id": body["message_id"], "emoji": "🙏"}
    assert _neo_emojis(store, body["message_id"]) == ["🙏"]


def test_model_ack_lands_via_poll(client, app, store, fake_runner, sync_threads,
                                  monkeypatch):
    monkeypatch.setattr(qr, "_default_json", lambda *a, **k: {"emoji": "👀"})
    _login(client, app)
    n, _ = _seed(store)
    r = client.post(f"/api/tasks/{n}/messages", json={"body": "the site is down for Acme"})
    body = r.json()
    assert "neo_reaction" not in body
    assert _neo_emojis(store, body["message_id"]) == ["👀"]
    # And the poll shows it on the row, reactor labelled 'echo'.
    page = client.get(f"/api/tasks/{n}/messages?since=0").json()
    row = next(m for m in page["messages"] if m["id"] == body["message_id"])
    assert row["reactions"][0]["reactors"] == ["echo"]


def test_model_can_decline(client, app, store, fake_runner, sync_threads, monkeypatch):
    monkeypatch.setattr(qr, "_default_json", lambda *a, **k: {"emoji": None})
    _login(client, app)
    n, _ = _seed(store)
    body = client.post(f"/api/tasks/{n}/messages", json={"body": "draft a reply to Jim"}).json()
    assert _neo_emojis(store, body["message_id"]) == []


def test_no_ack_when_disabled(client, app, store, fake_runner, sync_threads, monkeypatch):
    monkeypatch.setenv("NEO_QUICK_REACT", "0")
    _login(client, app)
    n, _ = _seed(store)
    body = client.post(f"/api/tasks/{n}/messages", json={"body": "thanks!"}).json()
    assert "neo_reaction" not in body
    assert _neo_emojis(store, body["message_id"]) == []


# ---------------------------------------------------------------- noticing

def test_react_back_joins_and_never_toggles_off(client, app, store, sync_threads,
                                                monkeypatch):
    monkeypatch.setattr(qr, "_default_json", lambda *a, **k: {"emoji": "🎉"})
    _login(client, app)
    n, mid = _seed(store)
    r = client.post(f"/api/tasks/{n}/messages/{mid}/reactions", json={"emoji": "🎉"})
    assert r.status_code == 200
    assert _neo_emojis(store, mid) == ["🎉"]
    # The person removes theirs and adds it again: Neo's stays (add-only).
    client.post(f"/api/tasks/{n}/messages/{mid}/reactions", json={"emoji": "🎉"})
    client.post(f"/api/tasks/{n}/messages/{mid}/reactions", json={"emoji": "🎉"})
    assert _neo_emojis(store, mid) == ["🎉"]


def test_react_back_skipped_on_removal(client, app, store, sync_threads, monkeypatch):
    calls = []
    monkeypatch.setattr(qr, "_default_json",
                        lambda *a, **k: calls.append(1) or {"emoji": None})
    _login(client, app)
    n, mid = _seed(store)
    client.post(f"/api/tasks/{n}/messages/{mid}/reactions", json={"emoji": "👎"})
    client.post(f"/api/tasks/{n}/messages/{mid}/reactions", json={"emoji": "👎"})
    assert len(calls) == 1   # only the add asked the model


def test_reaction_reaches_the_next_turn_prompt(client, app, store, fake_runner,
                                               monkeypatch):
    monkeypatch.setattr(qr, "_default_json", lambda *a, **k: {"emoji": None})
    _login(client, app)
    n, mid = _seed(store)
    client.post(f"/api/tasks/{n}/messages/{mid}/reactions", json={"emoji": "👎"})
    client.post(f"/api/tasks/{n}/messages", json={"body": "redo it"})
    prompt = fake_runner["prompt"]
    assert "reacted 👎 to your message" in prompt
    assert "Q3 summary" in prompt
    # (On a cold turn the stored history precedes it; the digest rides
    # with the new message at the end, the part warm sessions also get.)
    assert prompt.rindex("reacted 👎") > prompt.rindex("Q3 summary") - 400
    # The stored row is what was typed, nothing more.
    rows = store.list_vulcan_messages(n, since_id=0)
    assert rows[-2 if rows[-1]["author"] == "echo" else -1]["body"] == "redo it"

    # Consumed: the next message does not repeat an old reaction.
    client.post(f"/api/tasks/{n}/messages", json={"body": "and another thing"})
    assert "reacted 👎" not in fake_runner["prompt"]


def test_neo_own_reactions_are_not_fed_back(store):
    n, mid = _seed(store)
    qr.add_neo_reaction(store, task_number=n, message_id=mid, emoji="👍")
    assert qr.reactions_digest(store, task_number=n, since_ts=0) == ""


# ---------------------------------------------------------------- tenant scope

def test_scoped_store_cannot_cross_into_another_owners_thread(store):
    n, mid = _seed(store)
    other = store.for_owner("someone-else@example.com")
    assert other.add_reaction(message_id=mid, task_number=n, reactor="echo",
                              emoji="👍", now=1) is False
    assert other.get_vulcan_message(mid) is None
    store.add_reaction(message_id=mid, task_number=n, reactor="alex@example.com",
                       emoji="👍", now=int(time.time()))
    assert other.list_task_reactions_since(n, 0) == []
    assert len(store.list_task_reactions_since(n, 0)) == 1
