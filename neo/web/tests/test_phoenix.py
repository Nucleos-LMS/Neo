"""Phoenix button (neo/web/phoenix.py + routes/phoenix.py).

Hermetic: throwaway SQLite Store, fake OAuth session, the model call and the
new thread's first turn are both replaced — nothing reaches a real model,
mailbox or Slack.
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

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

JSON = {"accept": "application/json"}
ALEX = "alex@example.com"
OTHER = "other@example.com"
BOSS = "boss@example.com"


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


class FakeModel:
    """Stands in for intelligence.complete_json. Emotion calls rate by
    keyword; post-mortem calls echo back per-moment prose."""

    def __init__(self):
        self.calls: list[str] = []

    def __call__(self, prompt, *, purpose, schema, max_tokens):
        self.calls.append(purpose)
        import re
        if purpose == "phoenix_emotions":
            out = []
            for mid, body in re.findall(r"^\[(\d+)\] (.*)$", prompt, re.M):
                b = body.lower()
                if "useless" in b or "again" in b:
                    out.append({"id": int(mid), "emotion": "frustration", "intensity": 0.9})
                elif "annoyed" in b:
                    out.append({"id": int(mid), "emotion": "impatience", "intensity": 0.7})
                elif "perfect" in b:
                    out.append({"id": int(mid), "emotion": "delight", "intensity": 0.95})
                else:
                    out.append({"id": int(mid), "emotion": "neutral", "intensity": 0.1})
            return {"ratings": out}
        ids = [int(x) for x in re.findall(r"^- \[(\d+)\]", prompt, re.M)]
        return {
            "title": "Quarterly Report Rebuild",
            "where_we_are": "Draft exists; numbers were wrong twice.",
            "done": ["Pulled the Q3 data"], "blocked": [{"item": "Finance sign-off", "on_whom": "Jordan"}],
            "upset": [{"message_id": i, "root_cause": f"cause-{i}", "resolution": f"fix-{i}"} for i in ids],
            "liked": [{"message_id": i, "why": f"why-{i}"} for i in ids],
            "went_wrong": ["Guessed numbers"], "went_right": ["Fast table"],
            "do_differently": ["Verify totals against the source"], "dont": ["Don't guess"],
            "keep_doing": ["Lead with the table"],
            "first_work_item": "Recompute the totals from the source sheet",
        }


def _real_stop():
    from neo.web import phoenix
    return phoenix._stop_old_worker


_REAL_STOP = _real_stop()


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "phoenix-test.db"))
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path / "workspaces"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ALEX},{OTHER},{BOSS}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("ECHO_PRIMARY_USER", BOSS)
    import neo.web.app as vulcan_app_mod
    from neo.web import phoenix
    phoenix._SCHEMA_DONE.clear()
    a = vulcan_app_mod.create_app()
    a.state.fake_model = FakeModel()
    a.state.first_turns = []

    def _first_turn(*, app, store, task, body, author):
        a.state.first_turns.append({"task": task["task_number"], "author": author})
        store.append_vulcan_message(task_number=task["task_number"], author=author,
                                    source="vulcan", body=body, now=int(time.time()))

    a.state.stopped = []

    def _stop_old_worker(store, tn):
        # Never signal real processes from a test: throwaway task numbers can
        # collide with a live neo_worker's on the box running the suite.
        a.state.stopped.append(tn)
        return {"scan_failed": False, "terminated": [], "killed": []}

    monkeypatch.setattr(phoenix, "_model_json", a.state.fake_model)
    monkeypatch.setattr(phoenix, "_first_turn", _first_turn)
    monkeypatch.setattr(phoenix, "_stop_old_worker", _stop_old_worker)
    return a


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email=ALEX):
    app.state.oauth = _FakeOAuth({"email": email, "name": "T"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _thread(app, owner=ALEX):
    """A throwaway thread: a frustrated message, a delighted one, a thumbs
    down + up, a pending card, an armed reminder, NOTES.md."""
    from neo.web.routes.tasks import _resolve_workspace
    s = app.state.store
    s = getattr(s, "_base", s)
    now = int(time.time())
    n, _ = s.get_or_create_task(
        thread_ts=f"web-{now}{id(app) % 1000}", session_uuid="s", conversation_id=None,
        local_task_id="x", user_message="build the report", now=now,
        task_kind="dm_claude", owner_email=owner)
    add = lambda author, body, **kw: s.append_vulcan_message(  # noqa: E731
        task_number=n, author=author, source="web", body=body, now=now, **kw)
    ids = {}
    ids["ask"] = add(owner, "Build the Q3 report please")
    ids["neo1"] = add("echo", "Here is the report with totals.")
    ids["mad"] = add(owner, "This is useless, the totals are wrong AGAIN")
    ids["neo2"] = add("echo", "Fixed table.")
    ids["happy"] = add(owner, "Perfect, that table layout is exactly right")
    ids["card"] = add("echo", "", kind="draft", draft_id="d-1",
                      draft_meta_json='{"subject": "Send report to Jordan", "to": ["k@x.com"]}')
    s.set_message_feedback(message_id=ids["neo1"], task_number=n, rater=owner,
                           verdict="down", comment="numbers made up", channel="web", now=now)
    s.set_message_feedback(message_id=ids["neo2"], task_number=n, rater=owner,
                           verdict="up", comment=None, channel="web", now=now)
    rid = s.create_reminder(user_email=owner, text="check finance reply",
                            next_at=now + 3600, tz="UTC", task_number=n, now=now)
    ws = _resolve_workspace(s.get_task(n))
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "NOTES.md").write_text("old notes: source sheet is Q3-final.xlsx\n")
    return n, rid, ids


def _base(app):
    s = app.state.store
    return getattr(s, "_base", s)


# --------------------------------------------------------------------------- #


def test_dry_run_returns_summary_and_plan_without_mutating(client, app):
    _login(client, app)
    n, rid, ids = _thread(app)
    r = client.post(f"/api/tasks/{n}/phoenix?dry_run=1", headers=JSON)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["dry_run"] is True and "new_task" not in d
    assert d["plan"]["reminders_to_repoint"] == [rid]
    assert [c["title"] for c in d["plan"]["cards_listed"]] == ["Send report to Jordan"]
    assert "What upset you most" in d["summary"] and "What you liked most" in d["summary"]
    b = _base(app)
    assert b.get_reminder(rid)["task_number"] == n
    assert b.get_task(n)["status"] != "done"
    from neo.web import phoenix
    assert phoenix.successor_of(b, n) is None


def test_phoenix_creates_successor_repoints_reminder_and_retires(client, app):
    _login(client, app)
    n, rid, ids = _thread(app)
    r = client.post(f"/api/tasks/{n}/phoenix", headers=JSON)
    assert r.status_code == 200, r.text
    d = r.json()
    new = d["new_task"]
    b = _base(app)
    # Reminder re-pointed IN PLACE (same id, no duplicate).
    assert b.get_reminder(rid)["task_number"] == new
    assert [x["id"] for x in b.list_reminders(user_email=ALEX)] == [rid]
    # New task: same owner, first message is the summary, from task:<old>.
    nt = b.get_task(new)
    assert (nt["owner_email"] or "").lower() == ALEX
    first = [m for m in b.list_vulcan_messages(new) if m["kind"] == "message"][0]
    assert first["author"] == f"task:{n}"
    assert f"Phoenixed from #{n}" in first["body"]
    assert "Send report to Jordan" in first["body"]      # card LISTED
    assert app.state.first_turns == [{"task": new, "author": f"task:{n}"}]
    assert app.state.stopped == [n]          # old worker stopped (stubbed)
    # Cards are not duplicated into the new thread.
    assert not [m for m in b.list_vulcan_messages(new) if m["kind"] == "draft"]
    # Old thread retired with a forward link.
    assert b.get_task(n)["status"] == "done"
    last = b.list_vulcan_messages(n)[-1]
    assert f"#{new}" in last["body"] and last["author"] == "echo"
    assert "1 pending card stays live here." in last["body"]  # singular, not "card(s)"
    # NOTES.md carried with the handoff header + priority list.
    from neo.web.routes.tasks import _resolve_workspace
    notes = (_resolve_workspace(nt) / "NOTES.md").read_text()
    assert notes.startswith(f"# PHOENIX HANDOFF from task {n}")
    assert "Q3-final.xlsx" in notes and "Priority list" in notes
    assert "## Keep doing" in notes and "Lead with the table" in notes
    # Lineage both ways via /health.
    h = client.get(f"/api/tasks/{new}/health", headers=JSON).json()
    assert h["parent"]["task_number"] == n and h["parent"]["generation"] == 1
    assert client.get(f"/api/tasks/{n}/health", headers=JSON).json()["successor"]["task_number"] == new


def test_successor_inherits_star_shares_settings_and_old_is_archived(client, app):
    # The star moves to the new thread, the old one
    # is unstarred and archived; shares and self-driving setup carry over.
    _login(client, app)
    n, _, _ = _thread(app)
    b = _base(app)
    b.set_task_starred(n, True)
    with b._conn() as c:
        c.execute("INSERT INTO task_shares (task_number, email, shared_by, via, created_at) "
                  "VALUES (?, ?, ?, 'manual', 1)", (n, OTHER, ALEX))
        c.execute("UPDATE tasks SET self_driving = 1, self_driving_mins = 17, "
                  "model = 'claude-sonnet-5-5' WHERE task_number = ?", (n,))
    d = client.post(f"/api/tasks/{n}/phoenix", headers=JSON).json()
    new = d["new_task"]
    nt, ot = b.get_task(new), b.get_task(n)
    assert nt["starred"] is True and ot["starred"] is False
    assert ot["archived_at"] > 0 and ot["status"] == "done"
    assert nt["archived_at"] == 0
    assert [s["email"] for s in b.list_task_shares(new)] == [OTHER]
    assert nt["self_driving"] and nt["self_driving_mins"] == 17
    assert nt["model"] == "claude-sonnet-5-5"
    assert not ot["self_driving"]


def test_unstarred_thread_successor_stays_unstarred(client, app):
    _login(client, app)
    n, _, _ = _thread(app)
    new = client.post(f"/api/tasks/{n}/phoenix", headers=JSON).json()["new_task"]
    assert _base(app).get_task(new)["starred"] is False
    assert _base(app).get_task(n)["archived_at"] > 0


def test_second_call_returns_existing_successor(client, app):
    _login(client, app)
    n, _, _ = _thread(app)
    first = client.post(f"/api/tasks/{n}/phoenix", headers=JSON).json()
    calls = len(app.state.fake_model.calls)
    again = client.post(f"/api/tasks/{n}/phoenix", headers=JSON).json()
    assert again["already"] is True and again["new_task"] == first["new_task"]
    assert len(app.state.fake_model.calls) == calls  # no re-work


@pytest.fixture
def real_stop(app, monkeypatch):
    """The real stop step; only the signals are held back. What it was asked."""
    from neo.web import phoenix, task_lifecycle
    asked = []
    monkeypatch.setattr(phoenix, "_stop_old_worker", _REAL_STOP)
    monkeypatch.setattr(task_lifecycle, "kill_task_processes", lambda n, ws=None, **k: (
        asked.append((n, ws)), {"scan_failed": False, "terminated": [], "killed": [], "left": []})[1])
    return asked


def test_nothing_goes_out_of_a_retired_thread_on_a_timer(client, app, real_stop):
    _login(client, app)
    n, rid, _ = _thread(app)
    b = _base(app)
    b.schedule_draft_send(n, "d-1", int(time.time()) + 3600, created_by=ALEX)
    new = client.post(f"/api/tasks/{n}/phoenix", headers=JSON).json()["new_task"]
    assert b.get_scheduled_draft_send(n, "d-1")["status"] == "canceled"
    said = b.list_vulcan_messages(n)[-1]["body"]
    assert "1 scheduled send from this thread was canceled and not sent" in said
    assert real_stop == [(n, None)]             # jobs in its folder are handed on, so they live
    assert b.get_reminder(rid)["task_number"] == new and b.get_reminder(rid)["status"] == "pending"


def test_a_queued_post_and_work_that_would_not_stop_are_said(client, app, real_stop, monkeypatch):
    from neo.web import task_lifecycle
    monkeypatch.setattr(task_lifecycle, "kill_task_processes", lambda n, ws=None, **k: {
        "scan_failed": False, "terminated": [], "killed": [], "left": [1]})
    _login(client, app)
    n, _, _ = _thread(app)
    _base(app).append_vulcan_message(
        task_number=n, author="echo", source="web", body="", kind="draft", draft_id="q-1", now=int(time.time()),
        draft_meta_json='{"type": "buffer", "body": "x", "buffer_scheduled": true, "buffer_post_ids": ["p1"]}')
    client.post(f"/api/tasks/{n}/phoenix", headers=JSON)
    said = _base(app).list_vulcan_messages(n)[-1]["body"]
    assert "still queued" in said and "may still be running" in said


def test_the_new_thread_keeps_what_the_stop_ends_in_the_old_one(client, app, real_stop):
    _login(client, app)
    n, _, _ = _thread(app)
    b = _base(app)
    b.add_email_reply_watch(conversation_id="conv-1", task_number=n, owner_email=ALEX,
                            subject="Q3", now=int(time.time()))
    with b._conn() as c:
        c.execute("UPDATE tasks SET self_driving = 1 WHERE task_number = ?", (n,))
    new = client.post(f"/api/tasks/{n}/phoenix", headers=JSON).json()["new_task"]
    with b._conn() as c:
        watch = c.execute("SELECT task_number, active FROM email_reply_watches").fetchone()
        driving = dict(c.execute("SELECT task_number, self_driving FROM tasks").fetchall())
    assert tuple(watch) == (new, 1)
    assert driving[new] == 1 and not driving[n]


def test_the_thread_that_lost_the_race_is_stopped_before_it_is_deleted(client, app, real_stop, monkeypatch):
    """Two taps at once: another one took the place between the look and the claim."""
    from neo.web.routes import tasks
    _login(client, app)
    n, _, _ = _thread(app)
    b, real = _base(app), tasks.create_web_task

    def slow(store, owner, **kw):
        won, lost = real(store, owner, **kw), real(store, owner, **kw)
        with b._conn() as c:
            c.execute("INSERT INTO phoenix_lineage (parent_task, child_task, generation, mode, requester, "
                      "parent_fitness, postmortem_json, created_at) VALUES (?,?,1,'manual',?,1,'{}',1)",
                      (n, won, ALEX))
        b.create_reminder(user_email=ALEX, text="x", next_at=int(time.time()) + 60, tz="UTC",
                          task_number=lost, now=int(time.time()))
        slow.lost = lost
        return lost
    monkeypatch.setattr(tasks, "create_web_task", slow)
    d = client.post(f"/api/tasks/{n}/phoenix", headers=JSON).json()
    assert d["already"] is True and d["new_task"] != slow.lost
    assert [x[0] for x in real_stop] == [slow.lost]
    with b._conn() as c:
        assert c.execute("SELECT status FROM reminders WHERE task_number = ?",
                         (slow.lost,)).fetchone()[0] == "canceled"


def test_generation_increments_down_the_lineage(client, app):
    _login(client, app)
    n, _, _ = _thread(app)
    child = client.post(f"/api/tasks/{n}/phoenix", headers=JSON).json()["new_task"]
    grand = client.post(f"/api/tasks/{child}/phoenix", headers=JSON).json()
    assert grand["generation"] == 2


def test_auth_refusals(client, app):
    n, _, _ = _thread(app)
    assert client.post(f"/api/tasks/{n}/phoenix", headers=JSON).status_code == 401
    _login(client, app, OTHER)
    # Not shared: indistinguishable from missing.
    assert client.post(f"/api/tasks/{n}/phoenix", headers=JSON).status_code == 404
    # Shared: may read health, may NOT retire the owner's thread.
    _base(app).share_task(n, OTHER, shared_by=ALEX)
    assert client.get(f"/api/tasks/{n}/health", headers=JSON).status_code == 200
    r = client.post(f"/api/tasks/{n}/phoenix", headers=JSON)
    assert r.status_code == 403
    assert _base(app).get_task(n)["status"] != "done"


def test_super_admin_may_phoenix_someone_elses_thread(client, app):
    _login(client, app, OTHER)
    _base(app).set_user_role(OTHER, "super_admin")
    n, _, _ = _thread(app)
    r = client.post(f"/api/tasks/{n}/phoenix", headers=JSON)
    assert r.status_code == 200, r.text
    new = r.json()["new_task"]
    # Successor stays the ORIGINAL owner's thread.
    assert (_base(app).get_task(new)["owner_email"] or "").lower() == ALEX


# ---- emotions, moments, health -------------------------------------------- #


def test_emotions_ranked_once_and_cached(app):
    from neo.web import phoenix
    n, _, ids = _thread(app)
    b = _base(app)
    msgs = b.list_vulcan_messages(n)
    m = app.state.fake_model
    e1 = phoenix.rank_emotions(b, n, msgs)
    assert m.calls == ["phoenix_emotions"]
    assert e1[ids["mad"]]["emotion"] == "frustration"
    assert e1[ids["happy"]]["emotion"] == "delight"
    assert ids["neo1"] not in e1  # Neo's own rows are never scored
    e2 = phoenix.rank_emotions(b, n, msgs)
    assert m.calls == ["phoenix_emotions"] and e2 == e1  # cache hit, no call


def test_model_failure_leaves_messages_unscored(app):
    from neo.web import phoenix
    n, _, _ = _thread(app)
    b = _base(app)
    out = phoenix.rank_emotions(b, n, b.list_vulcan_messages(n),
                                model=lambda *a, **k: None)
    assert out == {} and phoenix.cached_emotions(b, n) == {}


def test_health_formula_negative_and_positive_signals():
    from neo.web import phoenix
    msgs = [{"id": 1, "author": "a@x.com", "kind": "message", "body": "hi"},
            {"id": 2, "author": "echo", "kind": "message", "body": "ok"}]
    base = phoenix.health(msgs, [], {})
    assert base["score"] == phoenix.NEUTRAL == 80 and base["poor"] is False
    sad = phoenix.health(msgs, [{"verdict": "down"}],
                         {1: {"emotion": "anger", "intensity": 1.0}})
    # 80 - 15 (thumbs) - (20 + 20) x 1.25 (strong, recent) = 15
    assert sad["score"] == 15 and any("strong" in r for r in sad["reasons"])
    glad = phoenix.health(msgs, [{"verdict": "down"}, {"verdict": "up"}],
                          {1: {"emotion": "anger", "intensity": 1.0}})
    assert glad["score"] == 20  # +5 for the thumbs-up (under the cap)
    joy = phoenix.health(msgs, [{"verdict": "down"}],
                         {1: {"emotion": "delight", "intensity": 1.0}})
    assert joy["score"] > sad["score"]  # positive emotion RAISES fitness
    awful = phoenix.health(msgs, [{"verdict": "down"}] * 5,
                           {1: {"emotion": "frustration", "intensity": 1.0}})
    assert awful["poor"] is True


def _recording_thread():
    """The exact throwaway thread from the Phase 1 recording (launch.py)."""
    msgs = [{"id": 1, "author": "alex@example.com", "kind": "message",
             "body": "Build the Q3 board report from the finance sheet please"},
            {"id": 2, "author": "echo", "kind": "message",
             "body": "Here is the Q3 report. Revenue totals: $1.0M, margin 10%."},
            {"id": 3, "author": "alex@example.com", "kind": "message",
             "body": "This is useless, the totals are wrong AGAIN. Use the Q3-final sheet."},
            {"id": 4, "author": "echo", "kind": "message",
             "body": "Rebuilt from Q3-final.xlsx: revenue $1.2M, margin 12%."},
            {"id": 5, "author": "alex@example.com", "kind": "message",
             "body": "Perfect, that regional table layout is exactly right"},
            {"id": 6, "author": "echo", "kind": "draft", "body": ""}]
    feedback = [{"message_id": 2, "verdict": "down", "comment": "made-up totals"},
                {"message_id": 4, "verdict": "up", "comment": ""}]
    emotions = {1: {"emotion": "neutral", "intensity": 0.1},
                3: {"emotion": "frustration", "intensity": 0.92},
                5: {"emotion": "delight", "intensity": 0.9}}
    return msgs, feedback, emotions


def test_health_recording_scenario_glows():
    """Review finding: this thread scored 85 and the button did NOT glow."""
    from neo.web import phoenix
    h = phoenix.health(*_recording_thread())
    assert h["score"] < 50 and h["poor"] is True, h
    # 80 - 15 (thumbs-down) - (20 + 20*0.92) * 1.25 (strong, recent)
    #    + min(5 (thumbs-up) + 4.5 (delight), cap 10) = 26.5 -> 26
    assert h["score"] == 26, h


def test_health_one_strong_negative_and_thumbs_down_is_poor_even_with_praise():
    """Worst case for the bar: weakest 'strong' (0.7), NOT recent, and the
    user then gives a thumbs-up and full delight. Still < 50."""
    from neo.web import phoenix
    u = lambda i, b: {"id": i, "author": "a@x.com", "kind": "message", "body": b}  # noqa: E731
    e = lambda i: {"id": i, "author": "echo", "kind": "message", "body": "ok"}  # noqa: E731
    msgs = [u(1, "mad"), e(2), u(3, "x"), e(4), u(5, "y"), e(6), u(7, "z"), e(8)]
    h = phoenix.health(msgs, [{"verdict": "down"}, {"verdict": "up"}],
                       {1: {"emotion": "frustration", "intensity": 0.7},
                        7: {"emotion": "delight", "intensity": 1.0}})
    assert h["score"] < 50 and h["poor"] is True, h
    # Many positives cannot buy it back either: recovery is capped.
    more = phoenix.health(msgs, [{"verdict": "down"}] + [{"verdict": "up"}] * 10,
                          {1: {"emotion": "frustration", "intensity": 0.7},
                           3: {"emotion": "delight", "intensity": 1.0},
                           5: {"emotion": "delight", "intensity": 1.0},
                           7: {"emotion": "delight", "intensity": 1.0}})
    assert more["score"] < 50, more
    assert any("capped" in r for r in more["reasons"]), more


def test_health_recent_strong_negative_weighs_more():
    from neo.web import phoenix
    u = lambda i: {"id": i, "author": "a@x.com", "kind": "message", "body": "m"}  # noqa: E731
    msgs = [u(1), u(2), u(3), u(4), {"id": 5, "author": "echo", "kind": "message", "body": "ok"}]
    old = phoenix.health(msgs, [], {1: {"emotion": "anger", "intensity": 0.8}})
    new = phoenix.health(msgs, [], {4: {"emotion": "anger", "intensity": 0.8}})
    assert new["score"] < old["score"]


def test_health_all_positive_thread_scores_high():
    from neo.web import phoenix
    msgs, _, _ = _recording_thread()
    h = phoenix.health(msgs, [{"verdict": "up"}, {"verdict": "up"}],
                       {1: {"emotion": "satisfaction", "intensity": 0.6},
                        3: {"emotion": "delight", "intensity": 0.9},
                        5: {"emotion": "delight", "intensity": 0.9}})
    assert h["score"] >= 80 and h["poor"] is False, h


def test_health_neutral_thread_is_in_the_middle_band():
    from neo.web import phoenix
    msgs, _, _ = _recording_thread()
    h = phoenix.health(msgs, [], {1: {"emotion": "neutral", "intensity": 0.1},
                                  3: {"emotion": "neutral", "intensity": 0.3},
                                  5: {"emotion": "neutral", "intensity": 0.2}})
    assert 70 <= h["score"] <= 85 and h["poor"] is False, h


def test_corrections_and_errors_lower_the_score():
    from neo.web import phoenix
    msgs = [{"id": 1, "author": "a@x.com", "kind": "message", "body": "No, I said the March file"},
            {"id": 2, "author": "echo", "kind": "message", "body": "⚠️ turn died — retrying"},
            {"id": 3, "author": "echo", "kind": "message", "body": "done"}]
    h = phoenix.health(msgs, [], {})
    assert h["score"] == phoenix.NEUTRAL - 6 - 8
    assert "1 correction / repeated asks" in h["reasons"]
    assert "1 errored/died/stopped turn" in h["reasons"]


def test_moment_ordering_strongest_first_and_feedback_included(app):
    from neo.web import phoenix
    n, _, ids = _thread(app)
    b = _base(app)
    g = phoenix.gather(b, b.get_task(n))
    emo = {ids["mad"]: {"emotion": "frustration", "intensity": 0.95},
           ids["ask"]: {"emotion": "impatience", "intensity": 0.65},
           ids["happy"]: {"emotion": "delight", "intensity": 0.8}}
    upset, liked = phoenix.moments(g, emo)
    assert [u["message_id"] for u in upset] == [ids["mad"], ids["neo1"], ids["ask"]]
    assert upset[1]["source"] == "thumbs" and "numbers made up" in upset[1]["quote"]
    assert [x["message_id"] for x in liked] == [ids["neo2"], ids["happy"]]


def test_postmortem_orders_upset_and_the_top_one_is_worked_first(app):
    from neo.web import phoenix
    n, _, ids = _thread(app)
    b = _base(app)
    d = phoenix.phoenix(b, b.get_task(n), requester=ALEX, dry_run=True)
    pm = d["postmortem"]
    assert pm["upset"][0]["message_id"] == ids["mad"]  # 0.9 frustration beats a 0.85 thumbs
    assert pm["upset"][0]["resolution"] == f"fix-{ids['mad']}"
    assert pm["liked"][0]["message_id"] == ids["happy"]  # 0.95 delight
    s = d["summary"]
    assert s.index("useless") < s.index("numbers made up")
    assert "First, without asking:** Recompute the totals" in s
    # The thread scored below 100 because of the frustration + thumbs-down.
    assert d["health"]["score"] < 100


def test_summary_renders_without_the_model(app):
    from neo.web import phoenix
    n, rid, _ = _thread(app)
    b = _base(app)
    phoenix.rank_emotions(b, n, b.list_vulcan_messages(n))  # cache some
    d = phoenix.phoenix(b, b.get_task(n), requester=ALEX, dry_run=True,
                        model=lambda *a, **k: None)
    assert d["postmortem"]["model_ok"] is False
    assert "What upset you most" in d["summary"]
    assert "check finance reply" in d["summary"]  # deterministic sections survive


def test_plural_helper():
    from neo.web import phoenix
    assert phoenix._n(1, "pending card") == "1 pending card"
    assert phoenix._n(2, "pending card") == "2 pending cards"
    assert phoenix._n(0, "stalled job") == "0 stalled jobs"


# ---- real progress: stages + async job ------------------------------------ #


def _poll(client, n, job, *, until=("done", "error"), timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        v = client.get(f"/api/tasks/{n}/phoenix/jobs/{job}", headers=JSON)
        assert v.status_code == 200, v.text
        v = v.json()
        if v["state"] in until:
            return v
        time.sleep(0.02)
    raise AssertionError(f"job {job} never reached {until}: {v}")


def test_engine_reports_every_stage_in_order(app):
    from neo.web import phoenix
    n, _, _ = _thread(app)
    seen: list[str] = []
    out = phoenix.phoenix(app.state.store, dict(_base(app).get_task(n)), requester=ALEX,
                          app=app, progress=seen.append)
    assert out["new_task"]
    assert seen == [k for k, _ in phoenix.STAGES] == ["read", "postmortem", "carry", "start"]


def test_dry_run_reports_only_the_read_stages(app):
    from neo.web import phoenix
    n, _, _ = _thread(app)
    seen: list[str] = []
    phoenix.phoenix(app.state.store, dict(_base(app).get_task(n)), requester=ALEX,
                    app=app, dry_run=True, progress=seen.append)
    assert seen == ["read", "postmortem"]


def test_broken_progress_reporter_never_breaks_the_phoenix(app):
    from neo.web import phoenix
    n, _, _ = _thread(app)

    def boom(key):
        raise RuntimeError("reporter down")
    out = phoenix.phoenix(app.state.store, dict(_base(app).get_task(n)), requester=ALEX,
                          app=app, progress=boom)
    assert out["new_task"] and _base(app).get_task(n)["status"] == "done"


def test_async_phoenix_returns_job_then_result(client, app):
    _login(client, app)
    n, rid, _ = _thread(app)
    r = client.post(f"/api/tasks/{n}/phoenix?async=1", headers=JSON)
    assert r.status_code == 202, r.text
    j = r.json()
    assert j["job"] and j["state"] in ("running", "done")
    assert [s["key"] for s in j["stages"]] == ["read", "postmortem", "carry", "start"]
    assert j["stages"][0]["label"] == "Reading the thread"
    v = _poll(client, n, j["job"])
    assert v["state"] == "done", v
    assert v["done"] == ["read", "postmortem", "carry", "start"]
    new = v["result"]["new_task"]
    assert new and v["result"]["old_task"] == n
    assert _base(app).get_task(n)["status"] == "done"
    assert client.get(f"/api/tasks/{n}/health", headers=JSON).json()["successor"]["task_number"] == new


def test_async_job_reports_the_real_stage_while_it_runs(client, app, monkeypatch):
    """Hold the post-mortem model call: the poll must say 'postmortem' with
    only 'read' done — not a guess, the step the engine is actually in."""
    import threading
    from neo.web import phoenix
    gate, entered = threading.Event(), threading.Event()
    fake = app.state.fake_model

    def slow(prompt, *, purpose, schema, max_tokens):
        if purpose == "phoenix_postmortem":
            entered.set()
            assert gate.wait(10)
        return fake(prompt, purpose=purpose, schema=schema, max_tokens=max_tokens)
    monkeypatch.setattr(phoenix, "_model_json", slow)
    _login(client, app)
    n, _, _ = _thread(app)
    job = client.post(f"/api/tasks/{n}/phoenix?async=1", headers=JSON).json()["job"]
    try:
        assert entered.wait(10)
        v = client.get(f"/api/tasks/{n}/phoenix/jobs/{job}", headers=JSON).json()
        assert v["state"] == "running"
        assert v["stage"] == "postmortem" and v["stage_index"] == 1
        assert v["done"] == ["read"]
        assert "result" not in v
        # A double tap joins the running job instead of racing a second one.
        again = client.post(f"/api/tasks/{n}/phoenix?async=1", headers=JSON).json()
        assert again["job"] == job
    finally:
        gate.set()
    assert _poll(client, n, job)["state"] == "done"


def test_async_job_failure_reports_error(client, app, monkeypatch):
    from neo.web import phoenix

    def broken(**kw):
        raise RuntimeError("spawn exploded")
    monkeypatch.setattr(phoenix, "_first_turn", broken)
    _login(client, app)
    n, _, _ = _thread(app)
    job = client.post(f"/api/tasks/{n}/phoenix?async=1", headers=JSON).json()["job"]
    v = _poll(client, n, job)
    assert v["state"] == "error"
    assert v["stage"] == "start"  # where it died, never claimed done
    assert v["done"] == ["read", "postmortem", "carry"]
    assert v["error"]["error"] == "phoenix_failed" and "spawn exploded" in v["error"]["detail"]


def test_async_job_is_private_to_its_starter(client, app):
    _login(client, app)
    n, _, _ = _thread(app)
    job = client.post(f"/api/tasks/{n}/phoenix?async=1", headers=JSON).json()["job"]
    _poll(client, n, job)
    # Wrong task number for the job: 404.
    assert client.get(f"/api/tasks/{n + 1}/phoenix/jobs/{job}", headers=JSON).status_code == 404
    assert client.get(f"/api/tasks/{n}/phoenix/jobs/nope", headers=JSON).status_code == 404
    # Someone else, even with the task shared: 404.
    _base(app).share_task(n, OTHER, shared_by=ALEX)
    _login(client, app, OTHER)
    assert client.get(f"/api/tasks/{n}/phoenix/jobs/{job}", headers=JSON).status_code == 404
    # Signed out: 401.
    client.cookies.clear()
    assert client.get(f"/api/tasks/{n}/phoenix/jobs/{job}", headers=JSON).status_code == 401


def test_async_phoenix_keeps_the_auth_refusals(client, app):
    n, _, _ = _thread(app)
    assert client.post(f"/api/tasks/{n}/phoenix?async=1", headers=JSON).status_code == 401
    _login(client, app, OTHER)
    assert client.post(f"/api/tasks/{n}/phoenix?async=1", headers=JSON).status_code == 404
    _base(app).share_task(n, OTHER, shared_by=ALEX)
    assert client.post(f"/api/tasks/{n}/phoenix?async=1", headers=JSON).status_code == 403
    assert _base(app).get_task(n)["status"] != "done"


# ---- 429 resilience: retry + never-unnamed successor --- #


def _flaky(app, fails: int):
    """The real FakeModel, but the first ``fails`` calls per purpose return
    None the way intelligence.complete_json does on an Anthropic 429."""
    fake = app.state.fake_model
    seen: dict[str, int] = {}

    def model(prompt, *, purpose, schema, max_tokens):
        seen[purpose] = seen.get(purpose, 0) + 1
        if seen[purpose] <= fails:
            return None
        return fake(prompt, purpose=purpose, schema=schema, max_tokens=max_tokens)
    return model, seen


def test_model_none_is_retried_with_backoff_then_succeeds(app, monkeypatch):
    from neo.web import phoenix
    slept: list[float] = []
    monkeypatch.setattr(phoenix, "_sleep", slept.append)
    model, seen = _flaky(app, fails=2)
    monkeypatch.setattr(phoenix, "_model_json", model)
    n, _, _ = _thread(app)
    out = phoenix.phoenix(app.state.store, dict(_base(app).get_task(n)), requester=ALEX,
                          app=app)
    assert seen == {"phoenix_emotions": 3, "phoenix_postmortem": 3}
    assert slept == [2.0, 6.0, 2.0, 6.0]
    assert out["postmortem"]["model_ok"] is True
    assert _base(app).get_task(out["new_task"])["ai_title"] == "🔥 Quarterly Report Rebuild"


def test_retry_is_bounded_to_three_attempts(app, monkeypatch):
    from neo.web import phoenix
    monkeypatch.setattr(phoenix, "_sleep", lambda s: None)
    calls: list[str] = []

    def dead(prompt, *, purpose, schema, max_tokens):
        calls.append(purpose)
        return None
    monkeypatch.setattr(phoenix, "_model_json", dead)
    assert phoenix._model_for(ALEX, None)("p", purpose="x", schema={}, max_tokens=1) is None
    assert calls == ["x", "x", "x"]


def test_retry_respects_the_time_budget(app, monkeypatch):
    from neo.web import phoenix
    monkeypatch.setattr(phoenix, "_sleep", lambda s: None)
    monkeypatch.setattr(phoenix, "_RETRY_BUDGET_SECS", 1.0)
    calls: list[str] = []
    monkeypatch.setattr(phoenix, "_model_json",
                        lambda p, *, purpose, schema, max_tokens: calls.append(purpose))
    phoenix._model_for(ALEX, None)("p", purpose="x", schema={}, max_tokens=1)
    assert calls == ["x"]  # a 2s backoff would blow a 1s budget: no retry


def test_successor_is_never_unnamed_when_the_model_is_down(app, monkeypatch):
    """When every model call 429s, the successor must not be left titled
    'New conversation'. It inherits the old thread's name."""
    from neo.web import phoenix
    monkeypatch.setattr(phoenix, "_sleep", lambda s: None)
    monkeypatch.setattr(phoenix, "_model_json", lambda p, **k: None)
    n, _, _ = _thread(app)
    b = _base(app)
    b.lock_title(n, "Weekly Report Sweep")
    out = phoenix.phoenix(app.state.store, dict(b.get_task(n)), requester=ALEX, app=app)
    nt = b.get_task(out["new_task"])
    assert out["postmortem"]["model_ok"] is False
    assert nt["ai_title"] == "🔥 Weekly Report Sweep"
    assert nt["title_locked"] == 1


def test_successor_title_fallback_chain():
    from neo.web import phoenix
    t = phoenix.successor_title
    assert t(7, {"ai_title": "Old"}, {"title": "New Name"}) == "🔥 New Name"
    assert t(7, {"ai_title": "🔥 Old"}, {}) == "🔥 Old"  # no double fire
    assert t(7, {"ai_title": "", "summary": "a summary"}, {"title": ""}) == "🔥 a summary"
    assert t(7, {}, {}) == "🔥 Phoenix of #7"


def test_summary_says_when_the_postmortem_model_failed(app):
    from neo.web import phoenix
    n, _, _ = _thread(app)
    b = _base(app)
    down = phoenix.phoenix(b, b.get_task(n), requester=ALEX, dry_run=True,
                           model=lambda *a, **k: None)["summary"]
    assert "post-mortem model call failed" in down and "data-only" in down
    up = phoenix.phoenix(b, b.get_task(n), requester=ALEX, dry_run=True)["summary"]
    assert "model call failed" not in up
