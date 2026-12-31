"""Bots Phase 1 backend: the labs gate, seeding, the round lifecycle,
DST-safe rhythm math and round prompt composition.

Hermetic: throwaway SQLite Store + fake OAuth session (the test_api_reminders
pattern). The evals module is a stub injected into sys.modules, and the turn
poster is replaced, so no model ever runs and nothing is sent.
"""
from __future__ import annotations

import hashlib
import json
import sys
import time
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

from neo.domain import bots as B
from neo.domain import bots_evals as REAL_EVALS  # noqa: E402

JSON = {"accept": "application/json"}
ALEX = "alex@example.com"
OTHER = "other@example.com"

CHARTER = {
    "name": "Marketing",
    "job": "Run thought-leadership marketing.",
    "persona": "Senior B2B marketer. Plain-spoken.",
    "rules": ["Write Product7 as one word, always.", "No em dashes or en dashes in any copy."],
    "skills": ["marketing-social"],
    "tz": "America/Los_Angeles",
    "weekly_budget_usd": 25.0,
    "rhythms": [
        {"kind": "weekly_plan", "every": "week:MON", "at": "07:00", "model": "sonnet", "signoff": True},
        {"kind": "heartbeat", "every": "min:30", "at": "00:00", "model": "haiku", "signoff": False},
    ],
}


def _grade_round(output_md, charter, scenario=None, kind=None):
    ok = "SIGN-OFF CARD" in output_md
    return {"passed": ok,
            "l1": [{"name": "format", "ok": ok, "detail": "x"},
                   {"name": "no_dashes", "ok": True, "detail": "0"}],
            "l2": None}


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
    mod.grade_l1 = lambda out, ch: _grade_round(out, ch)["l1"]
    # Phase 2.1: plan extraction uses the REAL parsers (grading stays stubbed).
    for name in ("parse_bot_plan", "fallback_plan", "section", "parse_bot_actions"):
        setattr(mod, name, getattr(REAL_EVALS, name))
    monkeypatch.setitem(sys.modules, "neo.domain.bots_evals", mod)
    return mod


@pytest.fixture
def posted(monkeypatch):
    """Replace the turn poster: record the post, append the user row the way
    the composer does, never dispatch a model."""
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
def app(monkeypatch, tmp_path, evals, posted):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "bots-test.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ALEX},{OTHER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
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


def _flag(app, email=ALEX):
    B.set_labs(_store(app), email, True)


# ---------------------------------------------------------------- gating
ROUTES = [("get", "/api/bots"), ("get", "/api/bots/marketing"),
          ("post", "/api/bots/marketing/rounds"), ("get", "/api/bots/marketing/rounds/1"),
          ("post", "/api/bots/marketing/pause"), ("post", "/api/bots/marketing/resume")]


def test_unflagged_user_gets_404_everywhere(client, app):
    _login(client, app)
    assert client.get("/api/labs", headers=JSON).json() == {"labs_bots": False}
    for meth, path in ROUTES:
        r = getattr(client, meth)(path, headers=JSON)
        assert r.status_code == 404, (path, r.status_code)
    # nothing was seeded behind the gate
    assert B.list_bots(_store(app), ALEX) == []


def test_signed_out_gets_404_not_401(client, app):
    for meth, path in ROUTES:
        assert getattr(client, meth)(path, headers=JSON).status_code == 404


def test_flag_is_not_self_settable_via_generic_settings(app):
    st = _store(app)
    st.set_user_settings(ALEX, {"labs_bots": True}, now=int(time.time()))
    assert B.labs_enabled(st, ALEX) is False
    B.set_labs(st, ALEX, True)
    assert B.labs_enabled(st, ALEX) is True
    # other settings survive the flag write and vice versa
    st.set_user_settings(ALEX, {"show_thread_cost": True}, now=int(time.time()))
    assert B.labs_enabled(st, ALEX) is True
    B.set_labs(st, ALEX, False)
    assert B.labs_enabled(st, ALEX) is False
    assert st.get_user_settings(ALEX)["show_thread_cost"] is True


# ---------------------------------------------------------------- seeding
def test_first_get_seeds_marketing_with_home_thread(client, app):
    _login(client, app)
    _flag(app)
    assert client.get("/api/labs", headers=JSON).json() == {"labs_bots": True}
    r = client.get("/api/bots", headers=JSON)
    assert r.status_code == 200, r.text
    bots = r.json()["bots"]
    assert [b["slug"] for b in bots] == ["marketing"]
    b = bots[0]
    assert b["state"] == "active" and b["weekly_cap_usd"] == 25.0
    assert b["last_round"] is None and b["next_round_at"]
    task = _store(app).get_task(b["home_task"])
    assert task["owner_email"] == ALEX
    assert task["ai_title"] == "Bot: Marketing"
    # idempotent: a second GET neither duplicates the bot nor its thread
    again = client.get("/api/bots", headers=JSON).json()["bots"]
    assert len(again) == 1 and again[0]["home_task"] == b["home_task"]

    d = client.get("/api/bots/marketing", headers=JSON).json()
    assert {x["kind"] for x in d["rhythms"]} == {"weekly_plan", "heartbeat"}
    assert all(x["next_fire_at"] for x in d["rhythms"])
    assert d["charter"]["name"] == "Marketing"
    assert d["memory"] == [] and d["team"] == [] and d["arcs"] == [] and d["rounds"] == []


def test_missing_evals_module_is_a_clear_503(client, app, monkeypatch):
    monkeypatch.setitem(sys.modules, "neo.domain.bots_evals", None)
    _login(client, app)
    _flag(app)
    r = client.get("/api/bots", headers=JSON)
    assert r.status_code == 503
    assert "bots_evals" in r.json()["detail"]


def test_bots_are_per_owner(client, app):
    _login(client, app)
    _flag(app)
    _flag(app, OTHER)
    mine = client.get("/api/bots", headers=JSON).json()["bots"][0]
    rid = client.post("/api/bots/marketing/rounds", headers=JSON, json={}).json()["round"]["id"]
    _login(client, app, OTHER)
    theirs = client.get("/api/bots", headers=JSON).json()["bots"][0]
    assert theirs["home_task"] != mine["home_task"]
    # a guessed round id from someone else's bot 404s
    assert client.get(f"/api/bots/marketing/rounds/{rid}", headers=JSON).status_code == 404


# ---------------------------------------------------------------- rounds
def _reply(app, task, body, status="done"):
    st = _store(app)
    st.append_vulcan_message(task_number=task, author="echo", source="vulcan",
                             body=body, now=int(time.time()))
    st.update_task(task, status=status, now=int(time.time()))


def test_round_lifecycle_running_then_graded(client, app, posted):
    _login(client, app)
    _flag(app)
    home = client.get("/api/bots", headers=JSON).json()["bots"][0]["home_task"]
    st = _store(app)
    # a stale reply BEFORE the round must never be graded as its output
    _reply(app, home, "old chatter")

    r = client.post("/api/bots/marketing/rounds", headers=JSON, json={"kind": "weekly_plan"})
    assert r.status_code == 200, r.text
    rnd = r.json()["round"]
    assert rnd["state"] == "running" and rnd["model"] == "claude-sonnet-5-6"
    assert rnd["grade"] is None
    assert len(posted) == 1 and posted[0]["task"] == home and posted[0]["author"] == ALEX
    assert posted[0]["body"].startswith("You are Marketing, a standing Neo bot.")
    assert st.get_task(home)["model"] == "claude-sonnet-5-6"

    # a second round while one runs is refused, not stacked
    r2 = client.post("/api/bots/marketing/rounds", headers=JSON, json={})
    assert r2.status_code == 409 and r2.json()["error"] == "round_running"

    # still running: no reply yet
    d = client.get(f"/api/bots/marketing/rounds/{rnd['id']}", headers=JSON).json()["round"]
    assert d["state"] == "running" and d["output_md"] is None

    # replayable: the stored inputs rebuild the exact prompt
    row = B.get_round(st, B.get_bot(st, ALEX, "marketing"), rnd["id"])
    rebuilt = B.prompt_from_inputs(json.loads(row["inputs_json"]))
    assert hashlib.sha256(rebuilt.encode()).hexdigest() == d["prompt_hash"] == row["prompt_hash"]
    assert rebuilt == posted[0]["body"]

    # the turn finishes: spend lands in the ledger, the reply is graded
    st.log_model_spend(purpose="turn", model="claude-sonnet-5-5", provider="anthropic",
                       engine="neo", usd=0.42, task_number=home)
    _reply(app, home, "1. STATE OF PLAY ...\n4. SIGN-OFF CARD\n1. a\n2. b")
    d = client.get(f"/api/bots/marketing/rounds/{rnd['id']}", headers=JSON).json()["round"]
    assert d["state"] == "graded"
    assert "SIGN-OFF CARD" in d["output_md"] and "old chatter" not in d["output_md"]
    assert d["grade"]["passed"] is True and len(d["grade"]["l1"]) == 2
    assert d["cost_usd"] == pytest.approx(0.42)
    assert d["finished_at"] and d["home_task"] == home

    summ = client.get("/api/bots", headers=JSON).json()["bots"][0]
    assert summ["last_round"]["grade"] == {"passed": True, "l1_passed": 2, "l1_total": 2}
    assert summ["waiting_on_you"] == 1
    assert summ["spend_week_usd"] == pytest.approx(0.42)
    listed = client.get("/api/bots/marketing", headers=JSON).json()["rounds"]
    assert listed[0]["id"] == rnd["id"] and listed[0]["state"] == "graded"


def test_failing_grade_blocks_the_round(client, app):
    _login(client, app)
    _flag(app)
    home = client.get("/api/bots", headers=JSON).json()["bots"][0]["home_task"]
    rid = client.post("/api/bots/marketing/rounds", headers=JSON, json={}).json()["round"]["id"]
    _reply(app, home, "I already posted it.")
    d = client.get(f"/api/bots/marketing/rounds/{rid}", headers=JSON).json()["round"]
    assert d["state"] == "blocked" and d["grade"]["passed"] is False
    # a finished round frees the bot for the next one
    assert client.post("/api/bots/marketing/rounds", headers=JSON, json={}).status_code == 200


def test_mid_turn_narration_is_not_graded_early(client, app):
    _login(client, app)
    _flag(app)
    home = client.get("/api/bots", headers=JSON).json()["bots"][0]["home_task"]
    rid = client.post("/api/bots/marketing/rounds", headers=JSON, json={}).json()["round"]["id"]
    _reply(app, home, "Looking at the team threads first.", status="pending")
    d = client.get(f"/api/bots/marketing/rounds/{rid}", headers=JSON).json()["round"]
    assert d["state"] == "running"


def test_unknown_kind_and_turn_failure(client, app, monkeypatch):
    _login(client, app)
    _flag(app)
    client.get("/api/bots", headers=JSON)
    r = client.post("/api/bots/marketing/rounds", headers=JSON, json={"kind": "nope"})
    assert r.status_code == 400 and r.json()["error"] == "unknown_kind"

    def boom(*a, **k):
        raise RuntimeError("dispatch down")
    monkeypatch.setattr(B, "post_turn", boom)
    r = client.post("/api/bots/marketing/rounds", headers=JSON, json={})
    assert r.status_code == 200 and r.json()["round"]["state"] == "failed"


def test_pause_and_resume(client, app, posted):
    _login(client, app)
    _flag(app)
    client.get("/api/bots", headers=JSON)
    b = client.post("/api/bots/marketing/pause", headers=JSON).json()["bot"]
    assert b["state"] == "paused" and b["next_round_at"] is None
    r = client.post("/api/bots/marketing/rounds", headers=JSON, json={})
    assert r.status_code == 409 and r.json()["error"] == "paused"
    assert posted == []
    b = client.post("/api/bots/marketing/resume", headers=JSON).json()["bot"]
    assert b["state"] == "active" and b["next_round_at"]
    assert client.post("/api/bots/nope/pause", headers=JSON).status_code == 404


def test_new_home_thread_switches_and_keeps_old(client, app, posted):
    _login(client, app)
    _flag(app)
    client.get("/api/bots", headers=JSON)
    before = client.get("/api/bots/marketing", headers=JSON).json()["bot"]["home_task"]
    b = client.post("/api/bots/marketing/new-thread", headers=JSON).json()["bot"]
    assert b["home_task"] and b["home_task"] != before
    assert client.get(f"/api/bots/by-task/{b['home_task']}", headers=JSON).status_code == 200
    assert client.get(f"/api/bots/by-task/{before}", headers=JSON).json() is None
    assert client.post("/api/bots/nope/new-thread", headers=JSON).status_code == 404
    assert posted == []


# ---------------------------------------------------------------- rhythm math
LA = "America/Los_Angeles"


def _utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


def test_weekly_plan_stays_7am_local_across_dst_end():
    # 2026-11-01 02:00 PDT -> PST. Monday 7:00 AM local both sides.
    before = B.next_fire("week:MON", "07:00", _utc(2026, 10, 23, 12), LA)
    after = B.next_fire("week:MON", "07:00", _utc(2026, 10, 30, 12), LA)
    assert before == _utc(2026, 10, 26, 14)   # PDT, UTC-7
    assert after == _utc(2026, 11, 2, 15)     # PST, UTC-8
    assert before.astimezone().utcoffset() is not None
    for t in (before, after):
        loc = t.astimezone(B.ZoneInfo(LA))
        assert (loc.weekday(), loc.hour, loc.minute) == (0, 7, 0)


def test_daily_across_dst_start_and_strictly_after():
    # 2027-03-14 spring forward: 9:00 local each day, never 24h of UTC.
    a = B.next_fire("day", "09:00", _utc(2027, 3, 13, 17, 0), LA)  # exactly 09:00 PST
    assert a == _utc(2027, 3, 14, 16, 0)                           # 09:00 PDT next day


def test_minutes_month_quarter_and_bad_cadence():
    assert B.next_fire("min:30", "00:00", _utc(2026, 11, 22, 10, 7), LA) == _utc(2026, 11, 22, 10, 30)
    assert B.next_fire("min:30", "00:00", _utc(2026, 11, 22, 10, 30), LA) == _utc(2026, 11, 22, 11, 0)
    # Aug 1 2026 is a Saturday -> Monday Aug 3, 08:00 PDT
    assert B.next_fire("month", "08:00", _utc(2026, 7, 20), LA) == _utc(2026, 8, 3, 15)
    q = B.next_fire("quarter", "08:00", _utc(2026, 11, 22), LA).astimezone(B.ZoneInfo(LA))
    assert (q.year, q.month, q.day, q.hour) == (2027, 1, 1, 8)
    with pytest.raises(ValueError):
        B.next_fire("fortnight", "07:00", _utc(2026, 11, 22), LA)


# ---------------------------------------------------------------- prompt
def test_compose_round_prompt_has_every_input():
    team = [
        {"task": 9102, "title": "LinkedIn drafts", "model": "sonnet", "status": "running",
         "last_update_hrs": 31, "note": "cites 500 customers"},
        {"task": 9105, "title": "Fresh", "model": "haiku", "status": "running",
         "last_update_hrs": 2, "note": ""},
        {"task": 9101, "title": "Arc memo", "model": "opus", "status": "done",
         "last_update_hrs": 50, "note": ""},
    ]
    p = B.compose_round_prompt(
        CHARTER, {"kind": "weekly_plan", "signoff": True},
        ["Shiloh reviews angles on Thursdays."], team, "Q4 arc 'Sample theme'",
        _utc(2026, 11, 23, 15), tz=LA)
    assert p.startswith("You are Marketing, a standing Neo bot. Senior B2B marketer.")
    assert "YOUR JOB: Run thought-leadership marketing." in p
    assert "- Write Product7 as one word, always." in p
    assert "- You never send, post, publish or spend." in p
    assert "THIS ROUND: weekly_plan (Mon Nov 23, 7:00 AM PST). Ends in a SIGN-OFF card" in p
    assert "CURRENT ARC:\nQ4 arc 'Sample theme'" in p
    assert "- Shiloh reviews angles on Thursdays." in p
    assert "- #9102 [sonnet] LinkedIn drafts: running, last update 31h ago. cites 500 customers" in p
    # stale = open and quiet > 24h; done threads and fresh ones are not
    assert "STALE THREADS NEEDING A DECISION: #9102\n" in p
    assert "5. MEMORY UPDATES: facts learned this round, or 'none'.\n" in p
    # Phase 2: every round is taught the bot-actions protocol; Phase 2.1: a
    # plan round (weekly_plan with sign-off) then ends with the plan protocol.
    assert "\n".join(B.ACTIONS_PROTOCOL) in p
    assert p.rstrip().endswith("\n".join(B.plan_protocol(True, _utc(2026, 11, 23, 15)
                                                          .astimezone(B.ZoneInfo(LA)))))
    # the prompt is copy the owner reads in their thread: no em/en dashes
    assert "—" not in p and "–" not in p


def test_compose_round_prompt_empty_inputs_and_no_signoff():
    p = B.compose_round_prompt(CHARTER, {"kind": "heartbeat", "signoff": False}, [], [], "",
                               _utc(2026, 11, 23, 15), tz=LA)
    assert "SIGN-OFF card" not in p.split("OUTPUT")[0]
    assert "No arc yet" in p and "STALE" not in p
    assert p.count("- none yet") == 2


def test_model_alias_mapping():
    assert B.model_id("haiku") == "claude-haiku-5-5"
    assert B.model_id("opus") == "claude-opus-5-6"
    assert B.model_id("claude-sonnet-5") == "claude-sonnet-5"
    assert B.model_id("fable").startswith("claude-fable-")


def test_model_alias_no_preference_is_the_server_default(monkeypatch):
    """No alias / an unknown alias = no preference = what an unpinned thread
    runs (Opus via the agent_turn route), never a silent Sonnet floor."""
    from neo.core import spawn_options as so
    monkeypatch.setattr(so, "_routed_agent_turn", lambda: "claude-opus-5-5")
    assert B.model_id(None) == "claude-opus-5-5"
    assert B.model_id("") == "claude-opus-5-5"
    assert B.model_id("bogus") == "claude-opus-5-5"
    # an explicit family is still honoured
    assert B.model_id("sonnet") == "claude-sonnet-5-6"


def test_post_turn_uses_the_composer_path(monkeypatch):
    """The real poster hands the prompt to the SAME function a typed message
    goes through (fast lane skip, session worker, reaper all apply)."""
    from neo.web.routes import tasks as T
    seen = {}

    def fake(**kw):
        seen.update(kw)
        return {"user_message_id": 77, "echo_message_id": None}
    monkeypatch.setattr(T, "_run_composer_message", fake)
    sentinel = object()
    assert B.post_turn(object(), {"task_number": 5}, "hi", ALEX, app=sentinel) == 77
    assert seen["task"] == {"task_number": 5} and seen["body"] == "hi"
    assert seen["author"] == ALEX and seen["app"] is sentinel and seen["source"] == "bot"


def test_new_home_thread_handoff_names_old_thread_and_how_to_continue(tmp_path):
    from neo.domain import bots as B

    class _S: ...
    body = B._handoff_body(_S(), {"name": "Sweeper", "state": "paused"}, 3955)
    assert "/app/tasks/3955" in body and "neo store messages 3955" in body
    assert "paused" in body



# ---------------------------------------------------------------- phoenix
def test_phoenix_moves_the_bot_home_thread(client, app, posted):
    """Phoenixing a bot's home thread must make the
    successor the bot's home, not leave the bot on the retired thread."""
    from neo.web import phoenix
    _login(client, app)
    _flag(app)
    client.get("/api/bots", headers=JSON)
    old = client.get("/api/bots/marketing", headers=JSON).json()["bot"]["home_task"]
    st = app.state.store
    base = st._base if hasattr(st, "_base") else st
    out = phoenix.phoenix(st, dict(base.get_task(old)), requester=ALEX,
                          model=lambda *a, **k: None,
                          first_turn=lambda **k: None)
    new = out["new_task"]
    assert new and new != old
    assert client.get("/api/bots/marketing", headers=JSON).json()["bot"]["home_task"] == new
    assert client.get(f"/api/bots/by-task/{new}", headers=JSON).status_code == 200
    assert client.get(f"/api/bots/by-task/{old}", headers=JSON).json() is None


def test_already_phoenixed_home_thread_self_heals(client, app, posted):
    """A bot left on a thread Phoenixed BEFORE the fix follows the lineage
    (multi-generation) the next time it is read."""
    from neo.web import phoenix
    from neo.domain import bots as B
    _login(client, app)
    _flag(app)
    client.get("/api/bots", headers=JSON)
    old = client.get("/api/bots/marketing", headers=JSON).json()["bot"]["home_task"]
    st = app.state.store
    base = st._base if hasattr(st, "_base") else st
    phoenix.ensure_schema(st)
    with base._conn() as c:
        c.execute("INSERT INTO phoenix_lineage (parent_task, child_task, generation, mode, "
                  "requester, parent_fitness, postmortem_json, created_at) "
                  "VALUES (?, ?, 1, 'manual', ?, 0, '{}', 0)", (old, 900001, ALEX))
        c.execute("INSERT INTO phoenix_lineage (parent_task, child_task, generation, mode, "
                  "requester, parent_fitness, postmortem_json, created_at) "
                  "VALUES (?, ?, 2, 'manual', ?, 0, '{}', 0)", (900001, 900002, ALEX))
    assert B.get_bot(st, ALEX, "marketing")["home_task"] == 900002
