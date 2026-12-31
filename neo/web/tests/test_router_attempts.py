"""Attempt accounting + "no authorized credential = no launch".

Behavioural pins for the reviewer's round-2 findings 7-10:

* run_with_seat_fallback re-runs ONLY a seat pre-work refusal, records the
  first attempt, and lets an execution error propagate untouched;
* cli_output_result treats an ``is_error`` result event as a failure and an
  absent result event as UNKNOWN cost (not $0);
* a timed-out swarm review still settles; a swarm lane settles BEFORE it is
  marked settled;
* seat_token.validate_live puts its one call on THE ledger (2xx only);
* with a populated ``$HOME/.claude/.credentials.json`` on the box, a refused
  decision launches NOTHING on the CLI, SDK and warm-session paths — so the
  login file is never what pays.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from neo.core import spawn_options as so  # noqa: E402

RATE = "Claude AI usage limit reached|1765000000"


@pytest.fixture
def login_home(tmp_path, monkeypatch):
    """A box whose HOME holds a real-looking claude.ai login, and NO payer
    the router may authorise (no org key anywhere it looks)."""
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / ".credentials.json").write_text(json.dumps(
        {"claudeAiOauth": {"accessToken": "sk-ant-oat01-LOGINFILE"}}))
    monkeypatch.setenv("HOME", str(home))
    for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "NEO_TURN_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(so, "org_api_key", lambda *a, **k: None, raising=False)
    monkeypatch.setenv("ECHO_TURN_USERS", "0")
    return home


# --------------------------------------------------------------------------
# pre_work_refusal / run_with_seat_fallback

def _seat_refusal(**over):
    r = {"meter": so.SEAT_METER, "is_error": True, "error": RATE,
         "num_turns": 1, "total_cost_usd": 0.0, "usage": {"output_tokens": 0}}
    r.update(over)
    return r


def test_a_seat_refused_before_any_work_is_a_pre_work_refusal():
    assert so.pre_work_refusal(_seat_refusal())


@pytest.mark.parametrize("over", [
    {"meter": so.API_METER},                       # not a seat
    {"error": "some other failure", "is_error": True},
    {"is_error": False},                           # it answered
    {"tool_calls": [{"name": "Bash"}]},            # did work
    {"usage": {"output_tokens": 12}},
    {"num_turns": 3},
    {"total_cost_usd": 0.02},
])
def test_any_evidence_of_work_is_not_a_pre_work_refusal(over):
    assert not so.pre_work_refusal(_seat_refusal(**over))


@pytest.mark.parametrize("over", [
    {"usage": None},                               # usage unknown
    {"usage": {}},                                 # no output count
    {"num_turns": None},                           # turns unknown
    {"cost_known": False},                         # no priced result event
    {"pre_work": False},                           # launcher saw work
])
def test_missing_evidence_is_never_pre_work(over):
    """UNKNOWN is not "no work" (round-2 review): absent usage/turns/cost
    never licenses a re-run."""
    r = _seat_refusal(**over)
    for k, v in over.items():
        if v is None:
            r.pop(k, None)
    assert not so.pre_work_refusal(r)


def test_the_launchers_own_observation_is_evidence():
    r = {"meter": so.SEAT_METER, "is_error": True, "error": RATE, "pre_work": True}
    assert so.pre_work_refusal(r)
    r["tool_calls"] = [{"name": "Bash"}]
    assert not so.pre_work_refusal(r)


def test_runner_stamps_pre_work_only_from_what_it_saw():
    from neo.core import runner
    seen = runner._observed(runner.RunResult(tool_calls=[{"name": "Bash"}]))
    assert seen.pre_work is False
    assert runner._observed(runner.RunResult()).pre_work is True
    ambiguous = runner._observed(runner.RunResult(last_assistant_text="API Error: 429"))
    assert ambiguous.pre_work is None


class _Parked:
    reason = so.REASON_SEAT_PARKED


def _fallback_rig(monkeypatch, parked=True):
    settled: list = []

    def _settle(store, res, **kw):
        settled.append((res, kw["source"]))
        return so.Settled(parked, True)

    monkeypatch.setattr(so, "_settle_attempt", _settle)
    monkeypatch.setattr(so, "billing_block", lambda *a, **k: None)
    monkeypatch.setattr(so, "auth_env", lambda *a, **k: _Parked())
    return settled


def test_fallback_reruns_only_a_pre_work_refusal_and_records_both(monkeypatch):
    settled = _fallback_rig(monkeypatch)
    runs = iter([_seat_refusal(attempt_id="a1"),
                 {"meter": so.API_METER, "is_error": False, "attempt_id": "a2"}])
    res, block = so.run_with_seat_fallback(lambda: next(runs), store=None,
                                           requester="p@example.com")
    assert block is None and res["attempt_id"] == "a2"
    assert [(r["attempt_id"], s) for r, s in settled] == [
        ("a1", "spawn"), ("a2", "spawn-fallback")]


def test_fallback_never_reruns_a_seat_failure_that_did_work(monkeypatch):
    settled = _fallback_rig(monkeypatch)
    calls = []

    def once():
        calls.append(1)
        return _seat_refusal(tool_calls=[{"name": "Write"}], attempt_id="a1")

    res, _ = so.run_with_seat_fallback(once, store=None, requester="p@example.com")
    assert len(calls) == 1 and res["attempt_id"] == "a1"
    assert len(settled) == 1, "the first attempt must be on the ledger"


def test_fallback_does_not_rerun_when_the_router_says_otherwise(monkeypatch):
    _fallback_rig(monkeypatch)

    class _Ready:
        reason = so.REASON_SEAT_READY

    monkeypatch.setattr(so, "auth_env", lambda *a, **k: _Ready())
    calls = []
    so.run_with_seat_fallback(lambda: calls.append(1) or _seat_refusal(),
                              store=None, requester="p@example.com")
    assert len(calls) == 1


def test_an_execution_error_propagates_and_is_not_rerun(monkeypatch):
    settled = _fallback_rig(monkeypatch)

    def boom():
        raise RuntimeError("launcher blew up")

    with pytest.raises(RuntimeError, match="launcher blew up"):
        so.run_with_seat_fallback(boom, store=None, requester="p@example.com")
    assert settled == []


# --------------------------------------------------------------------------
# cli_output_result

def test_is_error_event_fails_a_run_that_exited_zero():
    text = json.dumps({"type": "result", "is_error": True, "result": RATE,
                       "total_cost_usd": 0, "num_turns": 1})
    r = so.cli_output_result(text, failed=False, meter=so.SEAT_METER)
    assert r["is_error"] is True and r["cost_known"] is True
    assert so.looks_rate_limited(r)


def test_no_result_event_is_unknown_cost_not_zero():
    r = so.cli_output_result("killed mid-run, no json", failed=None)
    assert r["is_error"] is True
    assert r["cost_known"] is False


def test_a_clean_result_event_carries_cost_and_attempt():
    class D:
        attempt_id, payer, reason = "att-9", "org", so.REASON_SEAT_PARKED

    text = json.dumps({"type": "result", "is_error": False, "result": "ok",
                       "total_cost_usd": 0.25, "num_turns": 2})
    r = so.cli_output_result(text, failed=False, decision=D())
    assert (r["is_error"], r["cost_known"], r["total_cost_usd"]) == (False, True, 0.25)
    assert r["attempt_id"] == "att-9"


# --------------------------------------------------------------------------
# swarm review / swarm lanes settle

def test_a_timed_out_swarm_review_still_settles(monkeypatch):
    import swarm_review
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-review-test")
    monkeypatch.setattr(swarm_review, "_store", lambda: _JobStore())
    settles: list = []
    monkeypatch.setattr(so, "settle_cli_run",
                        lambda store, **kw: settles.append(kw) or so.Settled(False, True))

    def _timeout(cmd, **k):
        assert cmd[cmd.index("--settings") + 1] == so.guard_settings()   # the send guards
        assert "--strict-mcp-config" in cmd
        assert not set(so.HOOKLESS_ENV) & set(k["env"])
        raise subprocess.TimeoutExpired(cmd="claude", timeout=1)

    monkeypatch.setenv("CLAUDE_CODE_SAFE_MODE", "1")
    monkeypatch.setattr(swarm_review.subprocess, "run", _timeout)
    assert swarm_review._spawn_claude("p", "s", timeout=1) == "[TIMEOUT]"
    assert len(settles) == 1
    assert settles[0]["source"] == "swarm_review"
    assert settles[0]["decision"].system_job == "swarm_review"


def test_a_lane_starts_with_the_send_guards(monkeypatch, tmp_path):
    import swarm_lanes
    (tmp_path / "cwd").write_text(str(tmp_path))
    (tmp_path / "run.log").write_text("")
    env = {"PATH": "/bin", **dict.fromkeys(so.HOOKLESS_ENV, "1")}

    class Yes(tuple):
        authorized, attempt_id, reason = True, "a1", ""
    monkeypatch.setattr(swarm_lanes, "_open_store", lambda: None)
    monkeypatch.setattr(swarm_lanes, "_lane_requester", lambda s, c: "p@example.com")
    monkeypatch.setattr(so, "auth_env", lambda *a, **k: Yes((env, so.API_METER)))
    ran: list = []

    class Child:
        pid = 1

        def __init__(self, cmd, **kw):
            ran.append((cmd, kw["env"]))
    monkeypatch.setattr(swarm_lanes.subprocess, "Popen", Child)
    swarm_lanes._default_launch(tmp_path, {"parent_task": 7})
    cmd, got = ran[0]
    assert cmd[cmd.index("--settings") + 1] == so.guard_settings()
    assert "--strict-mcp-config" in cmd
    assert not set(so.HOOKLESS_ENV) & set(got)


class _JobStore:
    """A store for a named system job: no requester to look up."""


def test_a_swarm_review_with_no_store_runs_nothing(monkeypatch):
    """No ledger to settle into = no paid run."""
    import swarm_review
    monkeypatch.setattr(swarm_review, "_store", lambda: None)
    monkeypatch.setattr(swarm_review.subprocess, "run",
                        lambda *a, **k: pytest.fail("ran with no ledger"))
    monkeypatch.setattr(so, "settle_cli_run",
                        lambda *a, **k: pytest.fail("settled with no ledger"))
    assert "store unavailable" in swarm_review._spawn_claude("p", "s", timeout=1)


def _lane(tmp_path):
    lane = tmp_path / "lane"
    lane.mkdir()
    for name, val in (("pid", "4242"), ("meter", so.API_METER),
                      ("attempt_id", "lane-att"), ("log_offset", "0")):
        (lane / name).write_text(val + "\n")
    (lane / "run.log").write_text("")
    return lane


@pytest.mark.parametrize("committed", [True, False])
def test_a_lane_is_marked_settled_only_once_its_row_is_committed(
        monkeypatch, tmp_path, committed):
    import swarm_lanes
    lane = _lane(tmp_path)
    monkeypatch.setattr(swarm_lanes, "_alive", lambda pid: False)
    monkeypatch.setattr(swarm_lanes, "_lane_requester", lambda s, c: "p@example.com")
    monkeypatch.setattr(so, "settle_cli_run",
                        lambda store, **kw: so.Settled(False, committed))
    swarm_lanes._settle(lane, None, {"parent_task": 7})
    assert (lane / "settled_pid").exists() is committed


def test_a_lane_settles_before_it_is_marked_settled(monkeypatch, tmp_path):
    import swarm_lanes
    lane = tmp_path / "lane"
    lane.mkdir()
    for name, val in (("pid", "4242"), ("meter", so.API_METER),
                      ("attempt_id", "lane-att"), ("log_offset", "0")):
        (lane / name).write_text(val + "\n")
    (lane / "run.log").write_text("")
    monkeypatch.setattr(swarm_lanes, "_alive", lambda pid: False)
    monkeypatch.setattr(swarm_lanes, "_lane_requester", lambda s, c: "p@example.com")
    seen: list = []

    def _settle(store, **kw):
        seen.append((kw, (lane / "settled_pid").exists()))
        raise KeyboardInterrupt  # the tick dies right after settling

    monkeypatch.setattr(so, "settle_cli_run", _settle)
    with pytest.raises(KeyboardInterrupt):
        swarm_lanes._settle(lane, None, {"parent_task": 7})
    assert seen and seen[0][1] is False, "marked settled before the ledger saw it"
    assert seen[0][0]["attempt_id"] == "lane-att"
    assert not (lane / "settled_pid").exists()  # next tick settles again (idempotent id)


# --------------------------------------------------------------------------
# seat_token.validate_live — the one named exception, still on the ledger

@pytest.mark.parametrize("status,recorded", [(200, 1), (401, 0), (503, 0)])
def test_validate_live_records_only_a_served_call(monkeypatch, status, recorded):
    from neo.core import seat_token
    monkeypatch.delenv("NEO_SEAT_VALIDATE", raising=False)
    rows: list = []
    monkeypatch.setattr(so, "record_api_spend", lambda **kw: rows.append(kw))
    seat_token.validate_live("sk-ant-oat01-x", post=lambda *a: status)
    assert len(rows) == recorded
    if rows:
        assert rows[0]["payer"] == "seat:candidate"
        assert rows[0]["unpriced"] is True
        assert "sk-ant-oat01-x" not in json.dumps(rows[0], default=str)


# --------------------------------------------------------------------------
# no authorized credential = no launch, with a login file on the box

def test_cli_path_launches_nothing(monkeypatch, tmp_path, login_home):
    from neo.core import runner
    spawned: list = []
    monkeypatch.setattr(runner.subprocess, "Popen",
                        lambda *a, **k: spawned.append(k) or (_ for _ in ()).throw(
                            AssertionError("launched")))
    monkeypatch.setattr(runner, "_arm_wrapup_query", lambda ws: None)
    res = runner.run_claude("hi", tmp_path, claude_bin="/nonexistent/claude",
                            store=None, requester=None, task_number=None)
    assert spawned == [], "refused decision reached Popen (the login file would pay)"
    assert res.error


def test_sdk_path_raises_before_any_client(login_home):
    from neo.core import engine
    with pytest.raises(so.Unauthorized):
        engine._turn_env(requester=None, store=None, task_number=None)


def test_warm_session_path_never_builds_a_client(monkeypatch, tmp_path, login_home):
    from neo.web import neo_session
    monkeypatch.setattr(neo_session, "_workspace_for", lambda task: tmp_path / "ws")
    made: list = []
    mgr = neo_session.SessionManager(client_factory=lambda o: made.append(o))
    with pytest.raises(so.Unauthorized):
        asyncio.run(mgr._create_session({"task_number": 9, "owner_email": None},
                                        "system", store=None))
    assert made == [], "a client was built on a refused decision"


# --------------------------------------------------------------------------
# the promote gate: a named system job, refused = PromotionRefused

def _promote(monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "neo_promote", ROOT / "tools" / "neo_promote.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "neo_promote", mod)
    spec.loader.exec_module(mod)
    return mod


def test_the_gate_env_gets_the_routers_org_key_as_a_named_job(monkeypatch, tmp_path):
    ep = _promote(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-gate-test")
    # A named job still needs THE ledger store (no store = no payer, r3).
    from neo.core.storage import Store
    Store(tmp_path / "state.db")
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    seen: list = []
    real = so.auth_env
    monkeypatch.setattr(so, "auth_env",
                        lambda *a, **k: seen.append(k) or real(*a, **k))
    env = ep._gate_org_key({"PATH": "/bin", "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-x"})
    assert env["ANTHROPIC_API_KEY"] == "sk-ant-api03-gate-test"
    assert not env["CLAUDE_CODE_OAUTH_TOKEN"]
    assert seen and seen[0]["system_job"] == "promote_gate"


def test_the_gate_refuses_with_no_authorized_credential(monkeypatch, login_home):
    ep = _promote(monkeypatch)
    with pytest.raises(ep.PromotionRefused, match="no authorized Claude credential"):
        ep._gate_org_key({"PATH": "/bin"})


def test_the_gate_refuses_when_the_router_errors(monkeypatch):
    ep = _promote(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("router down")

    monkeypatch.setattr(so, "auth_env", boom)
    with pytest.raises(ep.PromotionRefused, match="router is unavailable"):
        ep._gate_org_key({"PATH": "/bin", "ANTHROPIC_API_KEY": "sk-ant-api03-caller"})
