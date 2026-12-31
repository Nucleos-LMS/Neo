"""Editing a sent message: the author-only PATCH route, the kept
history, the background note (diff formatting, consumed once), and the
materiality heuristic that decides whether Neo is woken.

Same hermetic setup as test_api_reactions.py: a throwaway SQLite Store, a fake
OAuth client, no real Claude run (the composer dispatch is stubbed).
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.core import message_edits as me  # noqa: E402


# ---------------------------------------------------------------------------
# Pure: materiality + diff + note
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("old,new", [
    ("Can you send teh plan to Bob", "Can you send the plan to Bob"),
    ("teh", "the"),
    ("send the report", "send the report."),
    ("lets go", "Let's go"),
    ("I recieve alot of mail", "I receive a lot of mail"),
    ("Jonh is here", "John is here"),
    ("send  it   now", "send it now"),
    ("send it to to Bob", "send it to Bob"),
])
def test_cosmetic_edits_are_not_material(old, new):
    assert me.is_material(old, new) is False


@pytest.mark.parametrize("old,new", [
    ("meet at 3pm", "meet at 4pm"),                   # number
    ("Do send it", "Don't send it"),                  # negation
    ("send to Bob", "send to Member_a"),                 # name
    ("send it on Monday", "send it on Tuesday"),      # date word
    ("please send the deck", "please send the deck urgently"),  # new word
    ("budget is $1,200", "budget is $12,000"),
    ("Please book the usual conference room for the planning session",
     "Please book a quiet room near engineering for the session"),  # >15%
])
def test_meaningful_edits_are_material(old, new):
    assert me.is_material(old, new) is True


def test_diff_quotes_change_with_context_and_cuts_long_text():
    filler = " ".join(f"word{i}" for i in range(80))
    old = f"{filler} please send teh plan to Bob {filler}"
    new = f"{filler} please send the plan to Bob {filler}"
    hunks, omitted = me.diff_hunks(old, new)
    assert omitted == 0 and len(hunks) == 1
    before, after = hunks[0]
    assert "teh plan" in before and "the plan" in after
    assert before.startswith("…") and before.endswith("…")
    assert len(before) < 200  # context, not the whole message


def test_diff_merges_near_changes_and_counts_overflow():
    words = [f"w{i}" for i in range(400)]
    new = list(words)
    for k in (10, 100, 200, 300, 390):  # five far-apart changes
        new[k] = f"X{k}"
    hunks, omitted = me.diff_hunks(" ".join(words), " ".join(new), max_hunks=4)
    assert len(hunks) == 4 and omitted == 1


def test_describe_edit_note_shape():
    # 2026-12-04 22:56 UTC = Fri Dec 4 2:56 PM PST
    created = 1796424960
    line = me.describe_edit("send teh plan", "send the plan",
                            created_at=created, edited_at=created + 60,
                            whose="Avery's message")
    assert line.startswith("Avery's message from Fri Dec 4 2:56 PM PST was changed:")
    assert '"send teh plan" -> "send the plan"' in line
    assert "Full diff" not in line  # one-liner: the snippet IS the diff
    multi = me.describe_edit("a\nb teh\nc", "a\nb the\nc",
                             created_at=created, edited_at=created)
    assert "Full diff" in multi and "-b teh" in multi and "+b the" in multi
    block = me.notes_block([line])
    assert block.startswith("[Message edited") and line in block


def test_gate_parses_and_fails_soft():
    yes = me.edit_changes_reply("at 3", "at 4", ["Booked for 3"],
                                complete_json=lambda *a, **k: {"matters": True})
    assert yes is True
    assert me.edit_changes_reply("a", "b", [],
                                 complete_json=lambda *a, **k: {"matters": True}) is False
    assert me.edit_changes_reply("a", "b", ["r"],
                                 complete_json=lambda *a, **k: None) is None

    def boom(*a, **k):
        raise RuntimeError("down")
    assert me.edit_changes_reply("a", "b", ["r"], complete_json=boom) is None


# ---------------------------------------------------------------------------
# Routes + storage
# ---------------------------------------------------------------------------

pytest.importorskip("authlib")
from fastapi.testclient import TestClient  # noqa: E402


class _FakeOAuthClient:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    def create_client(self, name: str):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "edits-test.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com,sam@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


@pytest.fixture
def store(app):
    return app.state.store


@pytest.fixture
def wakes(monkeypatch):
    """Capture (never run) the composer dispatch a wake would start."""
    from neo.web.routes import tasks as tasks_mod
    calls: list[dict] = []
    monkeypatch.setattr(tasks_mod, "_run_composer_message",
                        lambda **kw: calls.append(kw) or {})
    monkeypatch.setattr(tasks_mod, "_COMPOSER_RUN_SYNC", True)
    # Never a real model call from a test: the gate defaults to "no answer"
    # (tests that need a verdict override this after the fixture runs).
    monkeypatch.setattr(me, "_default_json", lambda *a, **k: None)
    return calls


def _login(client, app, email="alex@example.com"):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


_n = 0


def _seed(store, *, author="alex@example.com", body="send teh plan at 3pm"):
    global _n
    _n += 1
    now = int(time.time()) - 100
    tn, _ = store.get_or_create_task(
        thread_ts=f"thr-edit-{now}-{_n}", session_uuid="s", conversation_id=f"c-{_n}",
        local_task_id="1", user_message="hi", now=now, task_kind="dm_claude",
    )
    mid = store.append_vulcan_message(task_number=tn, author=author,
                                      source="vulcan", body=body, now=now)
    neo_mid = store.append_vulcan_message(task_number=tn, author="echo",
                                          source="vulcan", body="Done — sent at 3pm.",
                                          now=now + 5)
    store.update_task(tn, status="done", now=now + 6)
    return tn, mid, neo_mid


def _patch(client, tn, mid, body):
    return client.patch(f"/api/tasks/{tn}/messages/{mid}", json={"body": body})


def test_author_edits_own_message_and_history_is_kept(client, app, store, wakes):
    tn, mid, _ = _seed(store)
    _login(client, app)
    r = _patch(client, tn, mid, "send the plan at 3pm")
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["ok"] and j["material"] is False and j["woke"] is False
    assert j["message"]["body"] == "send the plan at 3pm"
    assert j["message"]["edits"][0]["body"] == "send teh plan at 3pm"
    assert store.get_vulcan_message(mid)["body"] == "send the plan at 3pm"
    # Second edit: both prior versions kept, oldest first.
    _patch(client, tn, mid, "send the plan at 4pm")
    hist = store.get_message_edits([mid], task_number=tn)[mid]
    assert [h["old_body"] for h in hist] == ["send teh plan at 3pm",
                                            "send the plan at 3pm"]
    # The poll advertises the change and the batch route returns the row.
    poll = client.get(f"/api/tasks/{tn}/messages?since=0").json()
    assert poll["edits_version"] == hist[-1]["id"]
    rows = client.get(f"/api/tasks/{tn}/edits?ids={mid}").json()["messages"]
    assert rows[0]["body"] == "send the plan at 4pm" and len(rows[0]["edits"]) == 2
    assert rows[0]["edited_at"]


def test_cannot_edit_someone_elses_or_neos_message(client, app, store, wakes):
    tn, mid, neo_mid = _seed(store, author="sam@example.com")
    _login(client, app)  # alex
    assert _patch(client, tn, mid, "hijacked").status_code == 403
    assert _patch(client, tn, neo_mid, "rewrote Neo").status_code == 403
    assert store.get_vulcan_message(mid)["body"] == "send teh plan at 3pm"
    assert store.get_vulcan_message(neo_mid)["body"] == "Done — sent at 3pm."
    assert store.get_message_edits([mid, neo_mid], task_number=tn) == {}


def test_message_id_must_belong_to_task(client, app, store, wakes):
    tn1, mid1, _ = _seed(store)
    tn2, _, _ = _seed(store)
    _login(client, app)
    assert _patch(client, tn2, mid1, "x").status_code == 404


def test_can_edit_message_guard_directly():
    from neo.web.routes.api import can_edit_message
    row = {"task_number": 7, "kind": "message", "author": "alex@example.com"}
    assert can_edit_message(row, "Alex@Example.com", task_number=7)
    assert not can_edit_message(row, "sam@example.com", task_number=7)
    assert not can_edit_message(row, "", task_number=7)
    assert not can_edit_message(row, "alex@example.com", task_number=8)
    assert not can_edit_message({**row, "author": "echo"}, "echo", task_number=7)
    assert not can_edit_message({**row, "author": "task:12"}, "task:12", task_number=7)
    assert not can_edit_message({**row, "kind": "draft"}, "alex@example.com", task_number=7)


def test_attachment_preamble_survives_an_edit(client, app, store, wakes):
    tn, mid, _ = _seed(store, body="")
    # Seed a body with the composer's attachment directive in front.
    with store._conn() as c:
        c.execute("UPDATE vulcan_thread_messages SET body = ? WHERE id = ?",
                  ("The user attached 1 file to this message. Use the Read tool "
                   "on each path below to see the content:\n  - /tmp/x/a.png"
                   "\n\nlook at teh chart", mid))
    _login(client, app)
    r = _patch(client, tn, mid, "look at the chart")
    assert r.status_code == 200, r.text
    raw = store.get_vulcan_message(mid)["body"]
    assert raw.startswith("The user attached 1 file") and raw.endswith("look at the chart")


def test_note_is_injected_once_into_the_next_turn(client, app, store, wakes):
    from neo.web.routes import tasks as tasks_mod
    tn, mid, _ = _seed(store)
    _login(client, app)
    _patch(client, tn, mid, "send the plan at 3pm")
    first = tasks_mod._with_edit_notes(store, tn, "next message")
    assert first.startswith("[Message edited")
    assert '"send teh plan at 3pm" -> "send the plan at 3pm"' in first
    assert first.endswith("next message")
    # Consumed: the following turn carries no note.
    assert tasks_mod._with_edit_notes(store, tn, "again") == "again"


def test_typo_fix_never_wakes(client, app, store, wakes):
    tn, mid, _ = _seed(store)
    _login(client, app)
    j = _patch(client, tn, mid, "send the plan at 3pm").json()
    assert j["woke"] is False and wakes == []


def test_material_edit_wakes_when_gate_agrees(client, app, store, wakes, monkeypatch):
    monkeypatch.setattr(me, "_default_json", lambda *a, **k: {"matters": True})
    tn, mid, _ = _seed(store)
    _login(client, app)
    j = _patch(client, tn, mid, "send teh plan at 5pm").json()
    assert j["material"] is True and j["woke"] is True
    assert len(wakes) == 1
    assert wakes[0]["origin"] == "reminder"
    assert wakes[0]["body"].startswith(me.WAKE_PREFIX)


def test_material_edit_stays_quiet_when_gate_says_no(client, app, store, wakes, monkeypatch):
    monkeypatch.setattr(me, "_default_json", lambda *a, **k: {"matters": False})
    tn, mid, _ = _seed(store)
    _login(client, app)
    _patch(client, tn, mid, "send teh plan at 5pm")
    assert wakes == []
    # ...but the note still reaches the next turn.
    from neo.web.routes import tasks as tasks_mod
    assert "5pm" in tasks_mod._with_edit_notes(store, tn, "x")


def test_running_turn_gets_the_note_instead_of_a_wake(client, app, store, wakes, monkeypatch):
    monkeypatch.setattr(me, "_default_json", lambda *a, **k: {"matters": True})
    tn, mid, _ = _seed(store)
    store.update_task(tn, status="pending", now=int(time.time()))
    _login(client, app)
    j = _patch(client, tn, mid, "send teh plan at 5pm").json()
    assert j["material"] is True and j["woke"] is False and wakes == []
    assert store.edit_note_pending(
        store.get_message_edits([mid], task_number=tn)[mid][-1]["id"],
        task_number=tn)


def test_wake_turn_prompt_carries_instruction_and_note(client, app, store, wakes):
    from neo.web.routes import tasks as tasks_mod
    tn, mid, _ = _seed(store)
    _login(client, app)
    _patch(client, tn, mid, "send teh plan at 5pm")
    out = tasks_mod._with_edit_notes(store, tn, me.wake_body("Alex", "Fri"))
    assert out.startswith("[Message edited")
    assert "Reply ONLY with what the edit changes" in out


def test_agent_turn_token_cannot_edit(client, app, store, wakes, monkeypatch):
    """A turn token signs as the requester; the agent holding it is still not
    the author. Simulated by marking the session user as token-injected."""
    from neo.web.routes import api as api_mod
    from neo.web.turn_auth import INJECTED_MARK
    tn, mid, _ = _seed(store)
    monkeypatch.setattr(api_mod, "_user_from_session",
                        lambda request: {"email": "alex@example.com", INJECTED_MARK: tn})
    monkeypatch.setattr(api_mod, "_can_access", lambda task, request: True)
    r = _patch(client, tn, mid, "agent rewrite")
    assert r.status_code == 403 and r.json()["error"] == "agents_cannot_edit"
