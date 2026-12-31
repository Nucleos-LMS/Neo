"""Bots Phase 2 backend: editable charter / rhythms / memory, the bots_tick
loop (DST-safe idempotent fires, paused + budget), the team watcher and
classifier, decision rounds, the bot-actions executor and throttled push.

Hermetic like test_bots_api: throwaway SQLite Store + fake OAuth session.
The turn poster and the push sender are replaced, so no model ever runs and
nothing is sent. The grader is a stub, but the bot-actions PARSER is the
real one from bots_evals (the executor must trust exactly what it accepts).
"""
from __future__ import annotations

import json
import sys
import time
import types
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

from neo.domain import bots as B  # noqa: E402
from neo.domain import bots_evals as REAL_EVALS  # noqa: E402
from neo.domain import bots_loop as L  # noqa: E402

ALEX = "alex@example.com"
OTHER = "other@example.com"
LA = ZoneInfo("America/Los_Angeles")

CHARTER = {
    "name": "Marketing",
    "job": "Run thought-leadership marketing.",
    "persona": "Senior B2B marketer.",
    "rules": ["No em dashes or en dashes in any copy."],
    "skills": ["marketing-social"],
    "tz": "America/Los_Angeles",
    "weekly_budget_usd": 25.0,
    "rhythms": [
        {"kind": "weekly_plan", "every": "week:MON", "at": "07:00", "model": "sonnet", "signoff": True},
        {"kind": "daily_work", "every": "day", "at": "09:00", "model": "sonnet", "signoff": False},
        {"kind": "heartbeat", "every": "min:30", "at": "00:00", "model": "haiku", "signoff": False},
    ],
}


def _grade_round(output_md, charter, scenario=None, kind=None):
    ok = "FAIL" not in output_md
    return {"passed": ok, "l1": [{"name": "stub", "ok": ok, "detail": "x"}], "l2": None}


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
def evals(monkeypatch):
    mod = types.ModuleType("neo.domain.bots_evals")
    mod.MARKETING_CHARTER = CHARTER
    mod.grade_round = _grade_round
    mod.parse_bot_actions = REAL_EVALS.parse_bot_actions
    # Phase 2.1: plan extraction uses the REAL parsers (grading stays stubbed).
    for name in ("parse_bot_plan", "fallback_plan", "section", "parse_bot_actions",
                 "trimmed_actions", "describe_action", "MAX_ACTIONS"):
        setattr(mod, name, getattr(REAL_EVALS, name))
    monkeypatch.setitem(sys.modules, "neo.domain.bots_evals", mod)
    return mod


@pytest.fixture
def posted(monkeypatch):
    calls = []

    def fake(store, task, body, author, *, app=None):
        base = store._base if hasattr(store, "_base") else store
        mid = base.append_vulcan_message(task_number=task["task_number"], author=author,
                                         source="bot", body=body, now=int(time.time()))
        base.update_task(task["task_number"], status="pending", now=int(time.time()))
        calls.append({"task": task["task_number"], "body": body, "author": author})
        return mid

    monkeypatch.setattr(B, "post_turn", fake)
    return calls


@pytest.fixture
def pushes(monkeypatch):
    sent = []
    monkeypatch.setattr(L, "send_push", lambda store, owner, title, body, url, task=None:
                        sent.append({"owner": owner, "title": title, "body": body, "url": url}))
    return sent


@pytest.fixture
def app(monkeypatch, tmp_path, evals, posted, pushes):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "bots-loop.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ALEX},{OTHER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("BOTS_CLASSIFIER_LLM", "0")
    B._ensured.clear()
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email=ALEX):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _store(app):
    st = app.state.store
    return st._base if hasattr(st, "_base") else st


def _bot(app, email=ALEX):
    st = _store(app)
    B.set_labs(st, email, True)
    B.ensure_seeded(st, email)
    return B.get_bot(st, email, "marketing")


def _fresh(app, bot):
    return B._rows(_store(app), "SELECT * FROM bots WHERE id = ?", (bot["id"],))[0]


def test_chat_in_home_thread_is_plan_feedback_only_while_a_plan_waits(app):
    from neo.domain import bots_loop as BL
    st = _store(app)
    bot = _bot(app)
    home = bot["home_task"]
    now = int(time.time())
    rid = B._exec(st, "INSERT INTO bot_rounds (bot_id, owner_email, kind, state, home_task,"
                  " output_md, actions_state, started_at) VALUES"
                  " (?, ?, 'weekly_plan', 'graded', ?, 'plan', 'awaiting_signoff', ?)",
                  (bot["id"], ALEX, home, now))
    # A plan waits: chat in the home thread is feedback on it.
    assert BL.awaiting_plan(st, ALEX, home)["round_id"] == rid
    # A non-bot task is never plan feedback.
    assert BL.awaiting_plan(st, ALEX, home + 10_000) is None
    # Paused bot: the feedback is refused with the reason, not dropped.
    B._exec(st, "UPDATE bots SET state = 'paused' WHERE id = ?", (bot["id"],))
    out = BL.request_plan_changes(st, ALEX, home, "tighten the arc")
    assert out["ok"] is False and out["error"] == "feedback_not_applied"
    assert "Resume" in out["detail"]


def _rh(app, bot, kind):
    return B._rows(_store(app), "SELECT * FROM bot_rhythms WHERE bot_id = ? AND kind = ?",
                   (bot["id"], kind))[0]


def _park_rhythms(app, bot, far=10 ** 11):
    """Push every rhythm into the far future so only what a test arms fires."""
    B._exec(_store(app), "UPDATE bot_rhythms SET next_fire_at = ? WHERE bot_id = ?",
            (far, bot["id"]))


def _team_task(app, bot, title="Draft posts", status="running"):
    st = _store(app)
    tn = B._create_home_task(st, bot["owner_email"], title)
    now = int(time.time())
    B._exec(st, "INSERT INTO bot_team (bot_id, owner_email, task, title, model, status,"
            " updated_at, created_at) VALUES (?, ?, ?, ?, 'sonnet', ?, ?, ?)",
            (bot["id"], bot["owner_email"], tn, title, status, now, now))
    st.update_task(tn, status="done", now=now)
    return tn


def _reply(app, task, body, **kw):
    st = _store(app)
    mid = st.append_vulcan_message(task_number=task, author="echo", source="vulcan",
                                   body=body, now=int(time.time()), **kw)
    st.update_task(task, status="done", now=int(time.time()))
    return mid


def _finish_round(app, bot, output):
    """Let the in-flight round's turn finish with ``output``."""
    st = _store(app)
    _reply(app, bot["home_task"], output)
    r = B.rounds(st, bot, limit=1)[0]
    return B.refresh_round(st, bot, r)


def _actions(*acts) -> str:
    return "Reasoning.\n\n```bot-actions\n" + json.dumps(list(acts)) + "\n```\n"


# ================================================================ routes
NEW_ROUTES = [("patch", "/api/bots/marketing"), ("post", "/api/bots/marketing/rhythms"),
              ("patch", "/api/bots/marketing/rhythms/1"), ("delete", "/api/bots/marketing/rhythms/1"),
              ("patch", "/api/bots/marketing/memory/1"), ("delete", "/api/bots/marketing/memory/1"),
              ("get", "/api/bots/marketing/team/live"), ("get", "/api/bots/marketing/events"),
              ("get", "/api/bots/by-task/1"), ("get", "/api/bots/task-index"),
              # Phase 2.1
              ("post", "/api/bots/marketing/rounds/1/approve"),
              ("post", "/api/bots/marketing/rounds/1/changes")]


def test_new_routes_404_without_the_flag(client, app):
    _login(client, app)
    for method, path in NEW_ROUTES:
        r = getattr(client, method)(path, **({"json": {}} if method in ("post", "patch") else {}))
        assert r.status_code == 404, (method, path, r.status_code)


def test_patch_charter_fields_and_summary_gains(client, app):
    _login(client, app)
    _bot(app)
    r = client.patch("/api/bots/marketing", json={
        "name": "Marketing Bot", "job": "Plan and run campaigns.", "persona": "Calm.",
        "rules": ["No hype.", "  "], "skills": ["marketing-social", "launch-note"],
        "weekly_cap_usd": 40, "autonomy": "ask"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["bot"]["name"] == "Marketing Bot" and d["bot"]["weekly_cap_usd"] == 40.0
    assert d["bot"]["autonomy"] == "ask"
    assert d["bot"]["live_team"] == 0 and d["bot"]["decided_today"] == 0
    assert d["charter"]["rules"] == ["No hype."] and d["charter"]["persona"] == "Calm."
    assert d["charter"]["weekly_budget_usd"] == 40.0
    full = client.get("/api/bots/marketing").json()
    assert full["charter"]["job"] == "Plan and run campaigns."
    assert all("enabled" in r for r in full["rhythms"])


@pytest.mark.parametrize("body,needle", [
    ({"weekly_cap_usd": 0}, "at least $1"),
    ({"weekly_cap_usd": "inf"}, "at least $1"),
    ({"weekly_cap_usd": "lots"}, "number"),
    ({"autonomy": "yolo"}, "auto or ask"),
    ({"name": ""}, "Name"),
    ({"rules": "be nice"}, "list"),
    ({"skills": ["Bad Skill!"]}, "not a valid skill"),
    ({"mood": "happy"}, "Unknown field"),
    ({}, "at least one"),
])
def test_patch_charter_validation_is_422_with_a_sentence(client, app, body, needle):
    _login(client, app)
    _bot(app)
    r = client.patch("/api/bots/marketing", json=body)
    assert r.status_code == 422, r.text
    assert needle in r.json()["error"]


def test_add_rhythm_and_validation(client, app):
    _login(client, app)
    _bot(app)
    ok = client.post("/api/bots/marketing/rhythms", json={
        "kind": "press_check", "every": "week:fri", "at": "10:30", "tz": "America/New_York",
        "model": "haiku", "signoff": False})
    assert ok.status_code == 200, ok.text
    rh = ok.json()["rhythm"]
    assert rh["every"] == "week:FRI" and rh["enabled"] is True and rh["next_fire_at"]
    fire = datetime.fromisoformat(rh["next_fire_at"])
    assert (fire.hour, fire.minute, fire.weekday()) == (10, 30, 4)
    bad = [({"kind": "x2", "every": "min:1", "at": "00:00", "tz": "UTC", "model": "haiku"}, "minutes"),
           ({"kind": "x2", "every": "week:FUNDAY", "at": "07:00", "tz": "UTC", "model": "haiku"}, "Every"),
           ({"kind": "x2", "every": "hourly", "at": "07:00", "tz": "UTC", "model": "haiku"}, "Every"),
           ({"kind": "x2", "every": "day", "at": "25:00", "tz": "UTC", "model": "haiku"}, "24 hour"),
           ({"kind": "x2", "every": "day", "at": "07:00", "tz": "Mars/Base", "model": "haiku"}, "time zone"),
           ({"kind": "x2", "every": "day", "at": "07:00", "tz": "../../etc/passwd", "model": "haiku"}, "time zone"),
           ({"kind": "x2", "every": "day", "at": "07:00", "tz": "UTC", "model": "gpt-5"}, "Model"),
           ({"kind": "x2", "every": "day", "at": "07:00", "tz": "UTC", "model": "haiku",
             "signoff": "yes"}, "true or false"),
           ({"kind": "Bad Kind", "every": "day", "at": "07:00", "tz": "UTC", "model": "haiku"}, "Kind"),
           ({"kind": "decision", "every": "day", "at": "07:00", "tz": "UTC", "model": "haiku"}, "reserved"),
           ({"kind": "press_check", "every": "day", "at": "07:00", "tz": "UTC", "model": "haiku"}, "already")]
    for body, needle in bad:
        r = client.post("/api/bots/marketing/rhythms", json=body)
        assert r.status_code == 422, (body, r.text)
        assert needle in r.json()["error"], (body, r.json())


def test_patch_rhythm_enable_disable_retime_and_delete(client, app):
    _login(client, app)
    bot = _bot(app)
    rid = _rh(app, bot, "daily_work")["id"]
    off = client.patch(f"/api/bots/marketing/rhythms/{rid}", json={"enabled": False})
    assert off.status_code == 200 and off.json()["rhythm"]["enabled"] is False
    assert off.json()["rhythm"]["next_fire_at"] is None
    assert _rh(app, bot, "daily_work")["next_fire_at"] is None
    on = client.patch(f"/api/bots/marketing/rhythms/{rid}",
                      json={"enabled": True, "at": "06:15", "model": "opus"}).json()["rhythm"]
    assert on["enabled"] and on["model"] == "opus" and on["at"] == "06:15"
    nxt = datetime.fromisoformat(on["next_fire_at"])
    assert nxt.timestamp() > time.time() and (nxt.hour, nxt.minute) == (6, 15)
    assert client.patch(f"/api/bots/marketing/rhythms/{rid}",
                        json={"kind": "other"}).status_code == 422
    assert client.patch(f"/api/bots/marketing/rhythms/{rid}",
                        json={"tz": "Not/AZone"}).status_code == 422
    assert client.patch("/api/bots/marketing/rhythms/99999", json={"enabled": False}).status_code == 404
    assert client.delete(f"/api/bots/marketing/rhythms/{rid}").json() == {"ok": True}
    assert client.delete(f"/api/bots/marketing/rhythms/{rid}").status_code == 404


def test_memory_edit_delete_and_owner_scoping(client, app):
    _login(client, app)
    bot = _bot(app)
    st = _store(app)
    mid = B.add_memory(st, bot, "Shiloh reviews on Thursdays.", confidence=0.8)
    r = client.patch(f"/api/bots/marketing/memory/{mid}", json={"fact": "Shiloh reviews on Wednesdays."})
    assert r.status_code == 200 and r.json()["memory"]["fact"] == "Shiloh reviews on Wednesdays."
    assert r.json()["memory"]["confidence"] == 1.0
    assert client.patch(f"/api/bots/marketing/memory/{mid}", json={"fact": ""}).status_code == 422
    assert client.patch(f"/api/bots/marketing/memory/{mid}",
                        json={"fact": "x" * 501}).status_code == 422
    # another flagged owner cannot touch Alex's memory or rhythms through their own bot
    _bot(app, OTHER)
    _login(client, app, OTHER)
    assert client.patch(f"/api/bots/marketing/memory/{mid}", json={"fact": "hijack"}).status_code == 404
    assert client.delete(f"/api/bots/marketing/memory/{mid}").status_code == 404
    rid = _rh(app, bot, "daily_work")["id"]
    assert client.patch(f"/api/bots/marketing/rhythms/{rid}", json={"enabled": False}).status_code == 404
    _login(client, app, ALEX)
    assert client.delete(f"/api/bots/marketing/memory/{mid}").json() == {"ok": True}
    assert B.memory(st, bot) == []


def test_team_live_events_and_by_task(client, app):
    _login(client, app)
    bot = _bot(app)
    tn = _team_task(app, bot, "Webinar copy")
    _reply(app, tn, "Draft one is in. Which headline do you prefer, A or B?")
    L.watch_team(_store(app), _fresh(app, bot))
    live = client.get("/api/bots/marketing/team/live").json()["team"]
    assert len(live) == 1
    row = live[0]
    assert row["task"] == tn and row["status"] == "asked_input" and row["model"] == "sonnet"
    assert "headline" in row["last_excerpt"] and len(row["last_excerpt"]) <= 200
    assert row["last_activity_at"] and row["decisions"] == 0
    assert set(row) == {"task", "title", "model", "status", "last_excerpt", "last_activity_at",
                        "cost_usd", "decisions"}
    B.add_event(_store(app), bot, "answer", "Answered", "plan says A", task=tn)
    ev = client.get("/api/bots/marketing/events?limit=5").json()["events"]
    assert ev[0]["kind"] == "answer" and ev[0]["task"] == tn
    assert set(ev[0]) == {"id", "at", "kind", "task", "summary", "why"}
    assert client.get("/api/bots/marketing").json()["bot"]["decided_today"] == 1
    assert client.get("/api/bots/marketing/team/live").json()["team"][0]["decisions"] == 1
    home = client.get(f"/api/bots/by-task/{bot['home_task']}").json()
    assert home["role"] == "home" and home["bot"]["slug"] == "marketing"
    assert client.get(f"/api/bots/by-task/{tn}").json()["role"] == "team"
    miss = client.get("/api/bots/by-task/999999")
    assert miss.status_code == 200 and miss.json() is None
    idx = client.get("/api/bots/task-index").json()["tasks"]
    home_ref = idx[str(bot["home_task"])]
    assert {k: home_ref[k] for k in ("slug", "name", "role")} == {
        "slug": "marketing", "name": bot["name"], "role": "home"}
    # task-list bot details: state, one worker per team thread
    # with the SAME status the bot page's live grid shows, and the last run.
    assert home_ref["state"] == bot["state"]
    assert home_ref["workers"] == [{"task": tn, "status": live[0]["status"]}]
    assert home_ref["last_run"] is None or {"kind", "state", "at"} <= set(home_ref["last_run"])
    assert idx[str(tn)]["role"] == "team" and idx[str(tn)]["slug"] == "marketing"
    assert idx[str(tn)]["status"] == "asked_input"
    assert "999999" not in idx
    # someone else's thread is not "theirs" even with the flag
    _bot(app, OTHER)
    _login(client, app, OTHER)
    other = client.get(f"/api/bots/by-task/{tn}")
    assert other.status_code == 200 and other.json() is None
    assert str(tn) not in client.get("/api/bots/task-index").json()["tasks"]


# ================================================================ firing
def test_due_rhythm_fires_once_and_rolls_forward(app, posted):
    st = _store(app)
    bot = _bot(app)
    _park_rhythms(app, bot)
    now = int(time.time())
    B._exec(st, "UPDATE bot_rhythms SET next_fire_at = ? WHERE bot_id = ? AND kind = 'daily_work'",
            (now - 5, bot["id"]))
    L.tick(st, now=now)
    L.tick(st, now=now)  # same minute again: must not double-fire
    assert len(posted) == 1 and posted[0]["task"] == bot["home_task"]
    assert B.rounds(st, bot)[0]["kind"] == "daily_work"
    assert _rh(app, bot, "daily_work")["next_fire_at"] > now
    assert any(e["summary"] == "daily_work fired on schedule" for e in B.events(st, bot))


def test_compare_and_set_loses_to_a_concurrent_tick(app, posted):
    st = _store(app)
    bot = _bot(app)
    _park_rhythms(app, bot)
    now = int(time.time())
    B._exec(st, "UPDATE bot_rhythms SET next_fire_at = ? WHERE bot_id = ? AND kind = 'daily_work'",
            (now - 5, bot["id"]))
    real = B._exec_n

    def racing(store, sql, args=()):
        if sql.startswith("UPDATE bot_rhythms SET next_fire_at"):
            real(store, "UPDATE bot_rhythms SET next_fire_at = next_fire_at + 1 WHERE id = ?",
                 (args[1],))  # another tick got there first
        return real(store, sql, args)

    B._exec_n = racing
    try:
        assert L.fire_due(st, _fresh(app, bot), now=now) is None
    finally:
        B._exec_n = real
    assert posted == []


def test_weekly_fire_rolls_forward_in_local_time_across_dst(app, posted):
    st = _store(app)
    bot = _bot(app)
    _park_rhythms(app, bot)
    # Mon Nov 2 2026 07:00 PST: DST ended the day before.
    fire_at = int(datetime(2026, 11, 2, 7, 0, tzinfo=LA).timestamp())
    B._exec(st, "UPDATE bot_rhythms SET next_fire_at = ? WHERE bot_id = ? AND kind = 'weekly_plan'",
            (fire_at, bot["id"]))
    assert L.fire_due(st, _fresh(app, bot), now=fire_at + 30) is not None
    nxt = datetime.fromtimestamp(_rh(app, bot, "weekly_plan")["next_fire_at"], LA)
    assert (nxt.month, nxt.day, nxt.hour, nxt.minute) == (11, 9, 7, 0)


def test_paused_disabled_and_unflagged_never_fire(app, posted):
    st = _store(app)
    bot = _bot(app)
    _park_rhythms(app, bot)
    now = int(time.time())
    B._exec(st, "UPDATE bot_rhythms SET next_fire_at = ? WHERE bot_id = ?", (now - 5, bot["id"]))
    B.set_state(st, ALEX, "marketing", "paused")
    L.tick(st, now=now)
    assert posted == []
    # skipped while paused: rolled forward, so resuming never bursts
    assert all(r["next_fire_at"] > now for r in B.rhythm_rows(st, bot))
    B.set_state(st, ALEX, "marketing", "active")
    B._exec(st, "UPDATE bot_rhythms SET next_fire_at = ?, enabled = 0 WHERE bot_id = ?",
            (now - 5, bot["id"]))
    L.tick(st, now=now)
    assert posted == []
    B._exec(st, "UPDATE bot_rhythms SET enabled = 1 WHERE bot_id = ?", (bot["id"],))
    B.set_labs(st, ALEX, False)
    L.tick(st, now=now)
    assert posted == []


def test_busy_home_thread_defers_the_fire(app, posted):
    st = _store(app)
    bot = _bot(app)
    _park_rhythms(app, bot)
    B.start_round(st, ALEX, "marketing", "daily_work")
    now = int(time.time())
    B._exec(st, "UPDATE bot_rhythms SET next_fire_at = ? WHERE bot_id = ? AND kind = 'heartbeat'",
            (now - 5, bot["id"]))
    L.tick(st, now=now)
    assert len(posted) == 1  # only the manual round
    assert _rh(app, bot, "heartbeat")["next_fire_at"] == now - 5  # still due


# ================================================================ budget
def test_budget_cap_pauses_and_notifies_once(app, posted, pushes, monkeypatch):
    st = _store(app)
    bot = _bot(app)
    tn = _team_task(app, bot)
    now = int(time.time())
    B._exec(st, "UPDATE bot_rhythms SET next_fire_at = ? WHERE bot_id = ?", (now - 5, bot["id"]))
    spend = {bot["home_task"]: 20.0, tn: 6.0}
    monkeypatch.setattr(B, "_ledger_usd", lambda store, task, since, until=None: spend.get(task))
    assert B.summary(st, _fresh(app, bot))["spend_week_usd"] == 26.0  # team counts
    L.tick(st, now=now)
    L.tick(st, now=now + 700)
    assert _fresh(app, bot)["state"] == "paused"
    assert posted == []
    assert [e["kind"] for e in B.events(st, bot)].count("pause") == 1
    assert sum("budget" in p["title"] for p in pushes) == 1


# ================================================================ rounds -> actions
def test_graded_round_actions_execute_exactly_once(app, posted):
    st = _store(app)
    bot = _bot(app)
    _park_rhythms(app, bot)
    B.start_round(st, ALEX, "marketing", "daily_work")
    _finish_round(app, bot, _actions(
        {"op": "spawn", "title": "LinkedIn drafts", "brief": "Draft 3 posts.", "model": "sonnet"},
        {"op": "remember", "fact": "Shiloh prefers Thursday reviews."},
        {"op": "publish", "channel": "linkedin"}))
    L.tick(st)
    L.tick(st)
    team = B.team_rows(st, bot)
    assert len(team) == 1 and team[0]["title"] == "LinkedIn drafts" and team[0]["model"] == "sonnet"
    tn = team[0]["task"]
    assert st.get_task(tn)["model"] == B.model_id("sonnet")
    briefs = [p for p in posted if p["task"] == tn]
    assert len(briefs) == 1 and briefs[0]["author"] == f"task:{bot['home_task']}"
    assert briefs[0]["body"].startswith("Draft 3 posts.")
    assert [m["fact"] for m in B.memory(st, bot)] == ["Shiloh prefers Thursday reviews."]
    kinds = [e["kind"] for e in B.events(st, bot)]
    assert kinds.count("spawn") == 1
    assert B.rounds(st, bot)[0]["actions_state"] == "done"


def test_blocked_signoff_and_ask_rounds_execute_nothing(app, posted, pushes):
    st = _store(app)
    bot = _bot(app)
    _park_rhythms(app, bot)
    spawn = {"op": "spawn", "title": "T", "brief": "B", "model": "haiku"}
    # blocked by L1
    B.start_round(st, ALEX, "marketing", "daily_work")
    _finish_round(app, bot, "FAIL\n" + _actions(spawn))
    L.tick(st)
    assert B.team_rows(st, bot) == [] and B.rounds(st, bot)[0]["actions_state"] == "blocked"
    assert any("blocked" in p["title"] for p in pushes)
    # sign-off rhythm: held, pushed at once
    B.start_round(st, ALEX, "marketing", "weekly_plan")
    _finish_round(app, bot, _actions(spawn))
    pushes.clear()
    L.tick(st)
    assert B.team_rows(st, bot) == [] and B.rounds(st, bot)[0]["actions_state"] == "awaiting_signoff"
    # Phase 2.1: the notice says what to do and opens the bot page (the PlanCard)
    assert any("Your plan is ready to approve" in p["title"] and p["url"] == "/app/bots/marketing"
               for p in pushes)
    # autonomy ask: proposed only
    B.update_bot(st, ALEX, "marketing", {"autonomy": "ask"})
    B.start_round(st, ALEX, "marketing", "daily_work")
    _finish_round(app, bot, _actions(spawn))
    L.tick(st)
    assert B.team_rows(st, bot) == [] and B.rounds(st, bot)[0]["actions_state"] == "proposed"


def test_pre_phase2_rounds_are_never_replayed(app, posted, tmp_path):
    """A round graded before the actions_state column existed is marked
    legacy by the migration, so the first tick cannot act on it."""
    import sqlite3
    db = tmp_path / "legacy.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE bot_rounds (id INTEGER PRIMARY KEY, bot_id INT, owner_email TEXT,"
              " kind TEXT, state TEXT, model TEXT, home_task INT, start_msg_id INT, prompt TEXT,"
              " prompt_hash TEXT, inputs_json TEXT, output_md TEXT, grade_json TEXT, cost_usd REAL,"
              " error TEXT, started_at INT, finished_at INT)")
    c.execute("INSERT INTO bot_rounds (bot_id, owner_email, kind, state) VALUES (1, 'a', 'x', 'graded')")
    c.commit()
    c.close()

    class S:
        db_path = str(db)

        def _conn(self):
            return sqlite3.connect(db)

    B.ensure_tables(S())
    with sqlite3.connect(db) as c:
        assert c.execute("SELECT actions_state FROM bot_rounds").fetchone()[0] == "legacy"
    B._ensured.discard(str(db))
    B.ensure_tables(S())  # second run: column exists, nothing re-marked or raised


# ================================================================ executor guards
def test_executor_refuses_cards_strangers_and_the_team_limit(app, posted):
    st = _store(app)
    bot = _fresh(app, _bot(app))
    mine = _team_task(app, bot, status="needs_human")
    stranger = B._create_home_task(st, ALEX, "Not the bot's")
    res = L.execute_actions(st, bot, [
        {"op": "answer", "task": mine, "reply": "Approved, send it."},
        {"op": "nudge", "task": mine, "message": "Go ahead."},
        {"op": "answer", "task": stranger, "reply": "hi"},
        {"op": "close", "task": stranger, "why": "x"},
    ])
    assert [r["ok"] for r in res] == [False, False, False, False]
    assert "never answer a card" in res[0]["detail"]
    assert posted == []
    for i in range(L.TEAM_LIMIT - 1):
        _team_task(app, bot, f"t{i}")
    res = L.execute_actions(st, bot, [{"op": "spawn", "title": "one more", "brief": "b",
                                       "model": "haiku"}])
    assert res[0]["ok"] is False and "limit" in res[0]["detail"]
    refused = [e for e in B.events(st, bot) if e["summary"].startswith("Refused")]
    assert len(refused) == 5


def test_executor_answer_nudge_close_and_hourly_post_limit(app, posted):
    st = _store(app)
    bot = _fresh(app, _bot(app))
    tn = _team_task(app, bot, status="asked_input")
    res = L.execute_actions(st, bot, [{"op": "answer", "task": tn, "reply": "Use hook B."}])
    assert res[0]["ok"] and posted[-1] == {"task": tn, "body": "Use hook B.",
                                            "author": f"task:{bot['home_task']}"}
    row = L._team_row(st, bot, tn)
    assert row["status"] == "running" and row["last_decision"] == "answer"
    acts = [{"op": "nudge", "task": tn, "message": f"n{i}"} for i in range(L.POSTS_PER_HOUR)]
    res = L.execute_actions(st, bot, acts)
    assert sum(r["ok"] for r in res) == L.POSTS_PER_HOUR - 1
    assert "this hour" in res[-1]["detail"]
    res = L.execute_actions(st, bot, [{"op": "close", "task": tn, "why": "shipped"}])
    assert res[0]["ok"] and L._team_row(st, bot, tn)["status"] == "done"
    assert B.summary(st, bot)["live_team"] == 0


# ================================================================ watcher + decisions
def test_asked_input_wakes_a_cheap_decision_round(app, posted):
    st = _store(app)
    bot = _bot(app)
    _park_rhythms(app, bot)
    tn = _team_task(app, bot, "Staff post")
    _reply(app, tn, "Two hooks drafted.\n\nShould I lead with the data story or the staff quote?")
    L.tick(st)
    r = B.rounds(st, bot)[0]
    assert r["kind"] == "decision" and r["model"] == B.model_id("haiku")
    assert "Should I lead with the data story" in r["prompt"]
    assert "```bot-actions" in r["prompt"]
    assert L._team_row(st, bot, tn)["status"] == "asked_input"
    assert any(e["kind"] == "evaluate" and e["task"] == tn for e in B.events(st, bot))
    # the decision round answers; the answer posts into the team thread
    _finish_round(app, bot, _actions({"op": "answer", "task": tn, "reply": "Lead with the quote."}))
    st.update_task(tn, status="done", now=int(time.time()))
    L.tick(st)
    assert posted[-1]["task"] == tn and posted[-1]["body"] == "Lead with the quote."
    # classified once: a second tick on the same reply launches nothing new
    n = len(B.rounds(st, bot, limit=50))
    L.tick(st)
    assert len(B.rounds(st, bot, limit=50)) == n


def test_needs_human_is_never_decided_and_pushes_at_once(app, posted, pushes):
    st = _store(app)
    bot = _bot(app)
    _park_rhythms(app, bot)
    tn = _team_task(app, bot, "Post")
    _reply(app, tn, "Ready to publish.", kind="draft", draft_id="d1",
           draft_meta_json=json.dumps({"type": "buffer"}))
    _reply(app, tn, "Tap approve to publish. Want me to change anything?")
    L.tick(st)
    assert L._team_row(st, bot, tn)["status"] == "needs_human"
    assert B.rounds(st, bot) == [] and posted == []
    assert any("needs your tap" in p["title"] for p in pushes)
    assert B.summary(st, _fresh(app, bot))["waiting_on_you"] >= 1
    assert B.team_live(st, bot)[0]["status"] == "waiting_you"
    # the owner taps: the card is confirmed, the row stops waiting
    with st._conn() as c:
        c.execute("UPDATE vulcan_thread_messages SET confirmed = 1 WHERE draft_id = 'd1'")
    L.tick(st)
    assert L._team_row(st, bot, tn)["status"] == "running"


def test_done_report_is_pushed_throttled_and_decided(app, posted, pushes):
    st = _store(app)
    bot = _bot(app)
    _park_rhythms(app, bot)
    a = _team_task(app, bot, "A")
    b = _team_task(app, bot, "B")
    _reply(app, a, "The landing page copy is final. All done.")
    _reply(app, b, "Finished the graphics brief, delivered to the doc.")
    L.tick(st)
    done_pushes = [p for p in pushes if "reports done" in p["title"]]
    assert len(done_pushes) == 1  # second batched by the 10 minute throttle
    r = B.rounds(st, bot)[0]
    assert r["kind"] == "decision" and "SAYS IT IS DONE" in r["prompt"]


def test_decision_rounds_cap_per_hour(app, posted):
    st = _store(app)
    bot = _bot(app)
    now = int(time.time())
    for _ in range(L.DECISIONS_PER_HOUR):
        B._exec(st, "INSERT INTO bot_rounds (bot_id, owner_email, kind, state, started_at,"
                " actions_state) VALUES (?, ?, 'decision', 'graded', ?, 'done')",
                (bot["id"], ALEX, now - 60))
    tn = _team_task(app, bot)
    _reply(app, tn, "Which do you want, A or B?")
    L.watch_team(st, _fresh(app, bot), now=now)
    assert L.maybe_decide(st, _fresh(app, bot), now=now) is None
    assert L._team_row(st, bot, tn)["trigger_at"] is not None  # kept for later


def test_ask_autonomy_pushes_instead_of_deciding(app, posted, pushes):
    st = _store(app)
    bot = _bot(app)
    _park_rhythms(app, bot)
    B.update_bot(st, ALEX, "marketing", {"autonomy": "ask"})
    tn = _team_task(app, bot)
    _reply(app, tn, "Should I use the long version?")
    L.tick(st)
    assert B.rounds(st, bot) == []
    assert any("asked a question" in p["title"] for p in pushes)


# ================================================================ classifier
@pytest.mark.parametrize("text,card,want", [
    ("Draft is ready. Which do you prefer, A or B?", False, "ASKED_INPUT"),
    ("I can go two ways.\n\nShould I keep it under 300 words", False, "ASKED_INPUT"),
    ("Let me know which headline to use.", False, "ASKED_INPUT"),
    ("All done: the final copy is in the doc.", False, "DONE"),
    ("[DRAFT_CARD: {\"type\":\"email\"}] Approve?", False, "NEEDS_HUMAN"),
    ("Anything", True, "NEEDS_HUMAN"),
    ("Working on section two now.", False, "PROGRESS"),
])
def test_classifier_heuristics(text, card, want):
    assert L.classify(text, card, use_llm=False) == want


def test_llm_classifier_is_optional_and_can_never_skip_a_card(monkeypatch):
    calls = []
    monkeypatch.setattr(L, "llm_classify", lambda t: calls.append(t) or "DONE")
    assert L.classify("Section two is drafted.", False, use_llm=True) == "DONE"
    assert L.classify("Section two is drafted.", False, use_llm=False) == "PROGRESS"
    monkeypatch.setattr(L, "llm_classify", lambda t: "NEEDS_HUMAN")
    assert L.classify("Section two is drafted.", False, use_llm=True) == "PROGRESS"
    assert L.classify("Ready.", True, use_llm=True) == "NEEDS_HUMAN"
    assert len(calls) == 1


# ================================================================ push throttle
def test_push_throttle_batches_but_never_delays_urgent(app, pushes):
    st = _store(app)
    bot = _fresh(app, _bot(app))
    t0 = int(time.time())
    assert L.notify(st, bot, "one", now=t0) is True
    assert L.notify(st, bot, "two", now=t0 + 60) is False
    assert L.notify(st, bot, "three", now=t0 + 120) is False
    assert L.notify(st, bot, "sign-off", urgent=True, now=t0 + 130) is True
    assert [p["title"] for p in pushes] == ["Marketing: one", "Marketing: sign-off"]
    assert L.flush_push(st, bot, now=t0 + 300) is False
    assert L.flush_push(st, bot, now=t0 + 601) is True
    assert pushes[-1]["title"] == "Marketing: 2 updates" and "two; three" in pushes[-1]["body"]
    assert L.flush_push(st, bot, now=t0 + 2000) is False
    assert [e["kind"] for e in B.events(st, bot)].count("notify") == 4


def test_tick_job_is_registered():
    from neo.domain import scheduled_jobs as sj
    job = next(j for j in sj.SEED_JOBS if j["slug"] == "bots_tick")
    assert job["every_secs"] == 60 and job["argv"][1:] == ["-m", "neo.domain.bots_loop", "--tick"]



# ================================================================ Phase 2.1: the plan
FIX = Path(__file__).resolve().parent / "bots_evals_fixtures"
ROUND8 = (FIX / "round8_output.md").read_text()
GOOD_PLAN = {
    "arc": {"title": "Proof Over Promises", "summary": "Four weeks of evidence-first posts.",
            "phases": [{"phase": "Research", "start": "2026-11-23", "end": "2026-11-27"},
                       {"phase": "Draft", "start": "2026-11-30", "end": "2026-12-11"}]},
    "window": {"label": "Week 1", "start": "2026-11-23", "end": "2026-11-27"},
    "items": [{"date": "2026-11-26", "title": "Pitches", "detail": "Top 3 angles.",
               "thread": "Angle Pitch Draft"},
              {"date": "2026-02-30", "title": "Bad date kept", "detail": "", "thread": None}],
    "asks": ["Approve the arc.", "Approve Week 1."],
}
GOOD_SPAWNS = [{"op": "spawn", "title": "Source Pull", "brief": "Collect citable claims.",
                "model": "haiku"},
               {"op": "spawn", "title": "Angle Research", "brief": "Five angles.", "model": "opus"}]


def _well_formed(plan=GOOD_PLAN, spawns=GOOD_SPAWNS) -> str:
    return ("**1. STATE OF PLAY**\nThe arc is proposed.\n\n**2. DECISIONS**\nNone.\n\n"
            "**3. NEW THREADS**\n1. Source Pull (haiku). Collect citable claims.\n"
            "2. Angle Research (opus). Five angles.\n\n"
            "**4. SIGN-OFF CARD**\n1. Approve the arc.\n2. Approve Week 1.\n\n"
            "**5. MEMORY UPDATES**\nNone.\n\n"
            "```bot-actions\n" + json.dumps(spawns) + "\n```\n\n"
            "```bot-plan\n" + json.dumps(plan) + "\n```\n")


def test_plan_kinds_agree_with_the_grader():
    assert set(B.PLAN_KINDS) == set(REAL_EVALS.PLAN_KINDS)


def test_plan_round_prompt_carries_both_protocols():
    now = datetime(2026, 11, 23, 15, tzinfo=ZoneInfo("UTC"))
    p = B.compose_round_prompt(CHARTER, {"kind": "weekly_plan", "signoff": True}, [], [], "",
                               now, tz="America/Los_Angeles")
    assert "```bot-actions" in p and "```bot-plan" in p
    assert p.index("ACTIONS:") < p.index("PLAN: this is a plan round")
    assert "HELD and run only when the owner approves" in p
    assert "Omitting them means approval starts nothing" in p
    assert "today is Mon 2026-11-23" in p and "America/Los_Angeles" in p
    assert "—" not in p and "–" not in p
    # monthly_review is plan-bearing without sign-off; heartbeat is not
    m = B.compose_round_prompt(CHARTER, {"kind": "monthly_review", "signoff": False}, [], [], "",
                               now, tz="America/Los_Angeles")
    assert "```bot-plan" in m and "HELD" not in m
    h = B.compose_round_prompt(CHARTER, {"kind": "heartbeat", "signoff": False}, [], [], "",
                               now, tz="America/Los_Angeles")
    assert "bot-plan" not in h
    # owner feedback rides in the prompt
    f = B.compose_round_prompt(CHARTER, {"kind": "weekly_plan", "signoff": True}, [], [], "",
                               now, tz="America/Los_Angeles", feedback="Less jargon.")
    assert "OWNER FEEDBACK ON THE LAST PLAN: Less jargon." in f


def test_bot_plan_parse_keeps_items_with_bad_dates():
    plan, errs = REAL_EVALS.parse_bot_plan(_well_formed())
    assert plan["arc"]["title"] == "Proof Over Promises"
    assert [p["phase"] for p in plan["arc"]["phases"]] == ["Research", "Draft"]
    assert plan["window"] == {"label": "Week 1", "start": "2026-11-23", "end": "2026-11-27"}
    assert plan["items"][0]["date"] == "2026-11-26"
    assert plan["items"][1] == {"date": None, "title": "Bad date kept", "detail": "", "thread": None}
    assert any("2026-02-30" in e for e in errs)
    assert plan["asks"] == ["Approve the arc.", "Approve Week 1."]
    # garbage never raises
    assert REAL_EVALS.parse_bot_plan("```bot-plan\nnot json\n```")[0] is None
    assert REAL_EVALS.parse_bot_plan("```bot-plan\n[1, 2]\n```")[0] is None
    assert REAL_EVALS.parse_bot_plan("no block") == (None, [])
    weird = {"arc": {"title": "T", "phases": [{"phase": "P", "start": "Nov 23", "end": 7}]},
             "items": [{"title": ""}, "x", {"title": "ok", "date": "2026-13-01"}]}
    p2, e2 = REAL_EVALS.parse_bot_plan("```bot-plan\n" + json.dumps(weird) + "\n```")
    assert p2["arc"]["phases"] == [{"phase": "P", "start": None, "end": None}]
    assert p2["items"] == [{"date": None, "title": "ok", "detail": "", "thread": None}]


def test_round8_fallback_parse():
    fb = REAL_EVALS.fallback_plan(ROUND8)
    assert fb["arc"]["title"] == "Training That Lasts"
    assert len(fb["asks"]) == 5 and fb["asks"][0].startswith("Approve the arc")
    assert "Reply" not in fb["asks"][-1]
    assert [t["model"] for t in fb["threads"]] == ["haiku", "opus", "sonnet"]
    assert fb["threads"][0]["title"] == "Source Pull: Approved Claims"
    assert fb["threads"][2]["brief"].startswith("Write short pitches")
    p = B.extract_plan(ROUND8)
    assert p["source"] == "fallback" and p["state_of_play"].startswith("The arc")


def test_l1_plan_check_fails_round8_and_passes_well_formed():
    ch = REAL_EVALS.MARKETING_CHARTER
    bad = REAL_EVALS.g_plan_blocks(ROUND8, ch, "weekly_plan")
    assert not bad["ok"] and "no bot-plan block" in bad["detail"]
    assert "no spawn" in bad["detail"]
    assert REAL_EVALS.g_plan_blocks(_well_formed(), ch, "weekly_plan")["ok"]
    # threads in prose but the bot-actions block forgotten: fails even with a plan
    no_acts = _well_formed().split("```bot-actions")[0] + "```bot-plan\n" + json.dumps(GOOD_PLAN) + "\n```"
    assert not REAL_EVALS.g_plan_blocks(no_acts, ch, "weekly_plan")["ok"]
    # not plan-bearing: not checked
    assert REAL_EVALS.g_plan_blocks(ROUND8, ch, "daily_work")["ok"]
    assert REAL_EVALS.g_plan_blocks(ROUND8, ch, "decision")["ok"]
    names = [c["name"] for c in REAL_EVALS.grade_l1(ROUND8, ch, "weekly_plan")]
    assert "plan_blocks" in names and names[-1] == "signoff_card"


def test_reply_after_stops_at_the_owners_next_message(app):
    st = _store(app)
    bot = _bot(app)
    home = bot["home_task"]
    now = int(time.time())
    start = st.append_vulcan_message(task_number=home, author=ALEX, source="bot",
                                     body="You are Marketing, a standing Neo bot.", now=now)
    st.append_vulcan_message(task_number=home, author="echo", source="vulcan", body="Part one.", now=now)
    st.append_vulcan_message(task_number=home, author="echo", source="vulcan", body="Part two.", now=now)
    st.append_vulcan_message(task_number=home, author=ALEX, source="vulcan", body="Which fields?", now=now)
    st.append_vulcan_message(task_number=home, author="echo", source="vulcan", body="Chat reply.", now=now)
    assert B._reply_after(st, home, start) == "Part one.\n\nPart two."


def _signoff_round(app, bot, output):
    st = _store(app)
    _park_rhythms(app, bot)
    B.start_round(st, ALEX, "marketing", "weekly_plan")
    r = _finish_round(app, bot, output)
    L.tick(st)
    return B.get_round(st, bot, r["id"])


def test_graded_plan_round_stores_plan_and_replaces_unapproved_arc(app):
    st = _store(app)
    bot = _bot(app)
    B._exec(st, "INSERT INTO bot_arcs (bot_id, owner_email, phase, state, approved, created_at)"
            " VALUES (?, ?, 'Kept', 'active', 1, 1), (?, ?, 'Old draft', 'active', 0, 1)",
            (bot["id"], ALEX, bot["id"], ALEX))
    r = _signoff_round(app, bot, _well_formed())
    assert r["actions_state"] == "awaiting_signoff"
    assert json.loads(r["plan_json"])["source"] == "block"
    phases = [(a["phase"], a["approved"]) for a in B.arcs(st, bot)]
    assert ("Kept", True) in phases and ("Old draft", False) not in phases
    assert ("Research", False) in phases and ("Draft", False) in phases
    plan = B.latest_plan(st, bot)
    assert plan["status"] == "awaiting_signoff" and plan["held_actions"] == 2
    assert [t["model"] for t in plan["threads"]] == ["haiku", "opus"]
    assert plan["arc"] == {"title": "Proof Over Promises", "summary": "Four weeks of evidence-first posts."}
    assert plan["window"]["start"] == "2026-11-23" and len(plan["items"]) == 2
    assert B.summary(st, bot)["waiting_on_you"] == 1


def test_get_bot_carries_the_plan(client, app):
    _login(client, app)
    bot = _bot(app)
    assert client.get("/api/bots/marketing").json()["plan"] is None
    _signoff_round(app, bot, _well_formed())
    plan = client.get("/api/bots/marketing").json()["plan"]
    want = {"round_id", "kind", "created_at", "status", "state_of_play", "arc", "phases", "window",
            "items", "asks", "threads", "held_actions", "output_md"}
    assert set(plan) == want and plan["kind"] == "weekly_plan"
    assert all(set(p) == {"phase", "start", "end", "approved"} for p in plan["phases"])


def test_approve_runs_held_actions_once(client, app, posted):
    _login(client, app)
    bot = _bot(app)
    st = _store(app)
    r = _signoff_round(app, bot, _well_formed())
    url = f"/api/bots/marketing/rounds/{r['id']}/approve"
    res = client.post(url, json={"note": "Go."})
    assert res.status_code == 200, res.text
    d = res.json()
    assert [x["ok"] for x in d["results"]] == [True, True]
    assert d["plan"]["status"] == "approved" and d["plan"]["held_actions"] == 0
    assert {t["title"] for t in B.team_rows(st, bot)} == {"Source Pull", "Angle Research"}
    assert all(a["approved"] for a in B.arcs(st, bot))
    assert any(e["summary"] == "Approved plan: 2 threads started" for e in B.events(st, bot))
    assert B.summary(st, bot)["waiting_on_you"] == 0
    again = client.post(url, json={})
    assert again.status_code == 409 and "already approved" in again.json()["error"]
    assert len(B.team_rows(st, bot)) == 2  # nothing ran twice
    # an unknown round is a 404, a bad note a 422
    assert client.post("/api/bots/marketing/rounds/9999/approve", json={}).status_code == 404


def test_approve_with_no_held_actions_spawns_the_fallback_threads(client, app, monkeypatch):
    _login(client, app)
    bot = _bot(app)
    st = _store(app)
    spawned = []

    def fake_exec(store, b, actions, *, round_id=None, now=None, app=None):
        spawned.extend(actions)
        return [{"op": a["op"], "task": 100 + i, "ok": True, "detail": "x"}
                for i, a in enumerate(actions)]

    monkeypatch.setattr(L, "execute_actions", fake_exec)
    r = _signoff_round(app, bot, ROUND8)  # stub grader passes it; real L1 would block it
    assert r["actions_state"] == "awaiting_signoff"
    plan = B.latest_plan(st, bot)
    assert plan["held_actions"] == 0 and len(plan["threads"]) == 3 and len(plan["asks"]) == 5
    assert plan["arc"]["title"] == "Training That Lasts"
    res = client.post(f"/api/bots/marketing/rounds/{r['id']}/approve", json={})
    assert res.status_code == 200, res.text
    assert [(a["op"], a["model"]) for a in spawned] == [("spawn", "haiku"), ("spawn", "opus"),
                                                        ("spawn", "sonnet")]
    assert spawned[0]["title"] == "Source Pull: Approved Claims"
    assert any(e["summary"] == "Approved plan: 3 threads started" for e in B.events(st, bot))


def test_changes_starts_a_same_kind_round_with_the_feedback(client, app, monkeypatch):
    _login(client, app)
    bot = _bot(app)
    st = _store(app)
    r = _signoff_round(app, bot, _well_formed())
    launched = []
    real = B.launch_round

    def fake_launch(store, b, kind, prompt, model_alias, inputs, **kw):
        launched.append({"kind": kind, "prompt": prompt, "inputs": inputs})
        return real(store, b, kind, prompt, model_alias, inputs, **kw)

    monkeypatch.setattr(B, "launch_round", fake_launch)
    url = f"/api/bots/marketing/rounds/{r['id']}/changes"
    assert client.post(url, json={}).status_code == 422
    assert client.post(url, json={"note": "x" * 2001}).status_code == 422
    res = client.post(url, json={"note": "Shorter, and no webinar."})
    assert res.status_code == 200, res.text
    assert launched[0]["kind"] == "weekly_plan"
    assert "OWNER FEEDBACK ON THE LAST PLAN: Shorter, and no webinar." in launched[0]["prompt"]
    assert res.json()["round_id"] == B.rounds(st, bot)[0]["id"]
    assert B.get_round(st, bot, r["id"])["actions_state"] == "changes_requested"
    # the new round is still running: approving the old one or asking again is a 409
    assert client.post(url, json={"note": "again"}).status_code == 409
    assert client.post(f"/api/bots/marketing/rounds/{r['id']}/approve", json={}).status_code == 409


def test_changes_409_while_a_round_is_busy(client, app, monkeypatch):
    _login(client, app)
    bot = _bot(app)
    st = _store(app)
    r = _signoff_round(app, bot, _well_formed())
    B.start_round(st, ALEX, "marketing", "daily_work")  # in flight
    res = client.post(f"/api/bots/marketing/rounds/{r['id']}/changes", json={"note": "Tweak."})
    assert res.status_code == 409 and "still" in res.json()["error"]
    assert B.get_round(st, bot, r["id"])["actions_state"] == "awaiting_signoff"


def test_newer_plan_supersedes_the_waiting_one(app):
    st = _store(app)
    bot = _bot(app)
    first = _signoff_round(app, bot, _well_formed())
    second = _signoff_round(app, bot, _well_formed())
    assert B.get_round(st, bot, first["id"])["actions_state"] == "superseded"
    assert B.latest_plan(st, bot)["round_id"] == second["id"]
    with pytest.raises(L.PlanError) as e:
        L.approve_plan(st, bot, first["id"])
    assert "newer plan" in e.value.detail


def test_backfill_plans_is_idempotent_and_cleans_round8(app):
    st = _store(app)
    bot = _bot(app)
    home = bot["home_task"]
    now = int(time.time())
    start = st.append_vulcan_message(task_number=home, author=ALEX, source="bot", body="prompt", now=now)
    clean = ROUND8.split("I'll look at the bot page")[0].strip()
    st.append_vulcan_message(task_number=home, author="echo", source="vulcan", body=clean, now=now)
    st.append_vulcan_message(task_number=home, author=ALEX, source="vulcan", body="what's editable?", now=now)
    st.append_vulcan_message(task_number=home, author="echo", source="vulcan", body="Chat.", now=now)
    rid = B._exec(st, "INSERT INTO bot_rounds (bot_id, owner_email, kind, state, home_task,"
                  " start_msg_id, output_md, actions_state, started_at) VALUES"
                  " (?, ?, 'weekly_plan', 'graded', ?, ?, ?, 'awaiting_signoff', ?)",
                  (bot["id"], ALEX, home, start, ROUND8, now))
    B._exec(st, "INSERT INTO bot_rounds (bot_id, owner_email, kind, state, output_md, started_at)"
            " VALUES (?, ?, 'daily_work', 'graded', 'x', ?)", (bot["id"], ALEX, now))
    assert B.backfill_plans(st) == 1
    assert B.backfill_plans(st) == 0
    r = B.get_round(st, bot, rid)
    assert r["output_md"] == clean
    plan = B.latest_plan(st, bot)
    assert plan["round_id"] == rid and plan["output_md"] == clean
    assert plan["arc"]["title"] == "Training That Lasts" and len(plan["threads"]) == 3


def test_waiting_items_list_what_waits_and_count_matches(app):
    """The band's "N waiting on you" pill links to each item, so summary()
    returns the items and waiting_on_you is exactly their count."""
    st = _store(app)
    bot = _bot(app)
    assert B.summary(st, bot)["waiting_items"] == []
    r = _signoff_round(app, bot, _well_formed())
    waiting = _team_task(app, bot, "Publish the launch post", status="needs_human")
    _team_task(app, bot, "Still drafting", status="running")
    untitled = _team_task(app, bot, "", status="needs_human")
    s = B.summary(st, _fresh(app, bot))
    items = s["waiting_items"]
    assert items[0] == {"kind": "plan", "round_id": r["id"], "title": "Plan awaiting your sign-off"}
    threads = [i for i in items if i["kind"] == "thread"]
    assert {(i["task"], i["title"]) for i in threads} == {
        (waiting, "Publish the launch post"), (untitled, f"Thread #{untitled}")}
    assert s["waiting_on_you"] == len(items) == 3
    # signing off drops the plan item; the threads still wait
    B._exec(st, "UPDATE bot_rounds SET actions_state = 'approved' WHERE id = ?", (r["id"],))
    s = B.summary(st, _fresh(app, bot))
    assert [i["kind"] for i in s["waiting_items"]] == ["thread", "thread"]
    assert s["waiting_on_you"] == 2


# ============================================ plan cap block
# Every later weekly plan was blocked: 11 or 12 actions against a
# 10-action limit, plus a "**3. NEW THREADS** (all held until you approve)"
# heading the parser did not see. A blocked plan can never be approved, yet
# the bot kept telling the owner it was waiting on his sign-off.
def _many(n):
    out = [{"op": "close", "task": 900 + i, "why": "Done."} for i in range(3)]
    out += [{"op": "spawn", "title": f"Fix {i}", "brief": "Fix it.", "model": "sonnet"}
            for i in range(n - 4)]
    return out + [{"op": "remember", "fact": "Feed at 117 rows."}]


def _round505(acts, threads_heading="**3. NEW THREADS** (all held until you approve)"):
    spawns = [a for a in acts if a["op"] == "spawn"]
    threads = ("\n\n" + threads_heading + "\n"
               + "".join(f"{i + 1}. {a['title']} (sonnet). Fix it.\n" for i, a in enumerate(spawns))
               if threads_heading else "")
    return ("**1. STATE OF PLAY**\nThe feed is at 117 rows.\n\n**2. DECISIONS**\n"
            "- #3995: stop." + threads + "\n\n**4. SIGN-OFF CARD**\n1. Approve the arc.\n"
            "2. Approve the held threads.\n\n**5. MEMORY UPDATES**\nNone.\n\n"
            "```bot-actions\n" + json.dumps(acts) + "\n```\n\n"
            "```bot-plan\n" + json.dumps(GOOD_PLAN) + "\n```\n")


def test_over_cap_actions_are_trimmed_not_an_l1_failure():
    acts = _many(12)
    kept, over, errs = REAL_EVALS.split_bot_actions(_round505(acts))
    assert len(kept) == REAL_EVALS.MAX_ACTIONS and errs == []
    assert [REAL_EVALS.describe_action(a) for a in over] == ["spawn: Fix 7", "remember: Feed at 117 rows."]
    assert REAL_EVALS.parse_bot_actions(_round505(acts)) == (kept, [])
    chk = REAL_EVALS.g_actions_json(_round505(acts), CHARTER, "weekly_plan")
    assert chk["ok"] and "2 over the 10-action limit trimmed" in chk["detail"]
    # an INVALID action still fails, and does not eat a slot under the cap
    bad = [{"op": "spawn", "title": "x", "brief": "y", "model": "gpt"}] + _many(10)
    kept2, over2, errs2 = REAL_EVALS.split_bot_actions(_round505(bad))
    assert len(kept2) == 10 and over2 == [] and errs2
    assert not REAL_EVALS.g_actions_json(_round505(bad), CHARTER, "weekly_plan")["ok"]
    # the whole round-505 shape now passes L1
    failed = [c for c in REAL_EVALS.grade_l1(_round505(acts), CHARTER, "weekly_plan") if not c["ok"]]
    assert failed == []


def test_format_reads_annotated_headings_and_new_threads_is_optional_when_empty():
    g = REAL_EVALS.g_format
    # the heading with a note after it is a heading
    assert g(_round505(_many(6)), CHARTER, "weekly_plan")["ok"]
    assert "Fix 0" in REAL_EVALS.section(_round505(_many(6)), "NEW THREADS")
    # no spawns and no NEW THREADS section: nothing to list, not a defect
    no_spawn = [{"op": "close", "task": 901, "why": "Done."}]
    assert g(_round505(no_spawn, threads_heading=None), CHARTER, "weekly_plan")["ok"]
    assert g(_round505([], threads_heading=None), CHARTER, "weekly_plan")["ok"]
    # spawns proposed but the section is missing: still a format failure
    miss = g(_round505(_many(6), threads_heading=None), CHARTER, "weekly_plan")
    assert not miss["ok"] and "NEW THREADS" in miss["detail"]
    # other sections are still required
    assert not g(_round505([]).replace("**2. DECISIONS**", "Decisions follow"), CHARTER,
                 "weekly_plan")["ok"]


def test_over_cap_signoff_plan_waits_with_the_trim_named_and_runs_ten(client, app, posted, pushes):
    _login(client, app)
    st = _store(app)
    bot = _bot(app)
    pushes.clear()
    r = _signoff_round(app, bot, _round505(_many(12)))
    assert r["state"] == "graded" and r["actions_state"] == "awaiting_signoff"
    push = [p for p in pushes if "ready to approve" in p["title"]]
    assert push and "2 more over the 10-action limit were trimmed" in push[0]["body"]
    assert "spawn: Fix 7" in push[0]["body"]
    assert any("trimmed 2 actions" in e["summary"] for e in B.events(st, bot))
    res = client.post(f"/api/bots/marketing/rounds/{r['id']}/approve", json={})
    assert res.status_code == 200, res.text
    assert len(res.json()["results"]) == 10


def test_blocked_plan_never_reports_awaiting_signoff(app, posted, pushes):
    st = _store(app)
    bot = _bot(app)
    pushes.clear()
    r = _signoff_round(app, bot, "FAIL\n" + _well_formed())
    assert r["state"] == "blocked" and r["actions_state"] == "blocked"
    assert B.plan_out(st, bot, r)["status"] == "blocked"
    titles = [p["title"] for p in pushes]
    assert any("blocked, nothing to approve" in t for t in titles), titles
    assert not any("ready to approve" in t for t in titles)
    assert not any("sign-off" in p["body"] for p in pushes)
    assert L.awaiting_plan(st, ALEX, bot["home_task"]) is None
    assert B.summary(st, bot)["waiting_on_you"] == 0
    # the next round is told the truth, so it stops saying "waiting on you"
    note = B.last_plan_note(st, bot)
    assert "BLOCKED" in note and "never be approved" in note and "Do NOT tell" in note
    rh = B._rows(st, "SELECT * FROM bot_rhythms WHERE bot_id = ? AND kind = 'daily_work'",
                 (bot["id"],))[0]
    prompt = B.prompt_from_inputs(B._round_inputs(st, bot, rh, int(time.time())))
    assert f"LAST PLAN: round {r['id']} (weekly_plan) was BLOCKED" in prompt
    assert "—" not in prompt and "–" not in prompt
    # a plan that passes says it is waiting, truthfully
    r2 = _signoff_round(app, bot, _well_formed())
    assert r2["actions_state"] == "awaiting_signoff"
    assert "waiting for the owner's sign-off" in B.last_plan_note(st, bot)


def test_annotated_list_items_are_not_headings_and_trimmed_spawns_still_count():
    # review finding: "2. Decisions (approve ...)" inside a SIGN-OFF CARD is an item
    text = _round505(_many(6)).replace(
        "1. Approve the arc.\n2. Approve the held threads.",
        "1. Approve the arc.\n2. Decisions (approve the three closes)\n"
        "3. New threads (all five held)")
    secs = REAL_EVALS.split_sections(text)
    assert len(REAL_EVALS.numbered_items(secs["SIGN-OFF CARD"])) == 3
    assert "Fix 0" in secs["NEW THREADS"] and "#3995" in secs["DECISIONS"]
    assert all(c["ok"] for c in REAL_EVALS.grade_l1(text, CHARTER, "weekly_plan"))
    # marked headings with a note still work: markdown # and __bold__
    assert "Fix 0" in REAL_EVALS.section(
        _round505(_many(6), threads_heading="### NEW THREADS (held)"), "NEW THREADS")
    # spawns that only appear past the cap still require NEW THREADS and satisfy plan_blocks
    acts = [{"op": "close", "task": 900 + i, "why": "Done."} for i in range(10)]
    acts += [{"op": "spawn", "title": "Late", "brief": "b", "model": "haiku"}]
    assert not REAL_EVALS.g_format(_round505(acts, threads_heading=None), CHARTER,
                                   "weekly_plan")["ok"]
    assert REAL_EVALS.g_plan_blocks(_round505(acts), CHARTER, "weekly_plan")["ok"]


def test_last_plan_note_names_an_older_plan_still_waiting(app, posted, pushes):
    st = _store(app)
    bot = _bot(app)
    ok = _signoff_round(app, bot, _well_formed())
    assert ok["actions_state"] == "awaiting_signoff"
    bad = _signoff_round(app, bot, "FAIL\n" + _well_formed())
    assert bad["state"] == "blocked"
    assert B.get_round(st, bot, ok["id"])["actions_state"] == "awaiting_signoff"
    note = B.last_plan_note(st, bot)
    assert f"round {bad['id']} (weekly_plan) was BLOCKED" in note
    assert f"round {ok['id']} (weekly_plan), is still waiting" in note
