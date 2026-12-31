"""The foreground limit (neo/core/foreground_budget.py).

A turn talks to the user; it does not grind in front of them. After the
budget, tool calls are refused except the detach hand-off, META tools and a
handful of read-only status checks. Pinned here:

* the classifier (incl. every smuggling shape we know of),
* the per-turn timer (fake clock): inside / past budget, grace, reset, idle,
* fail-OPEN on internal errors,
* the SDK hook's deny shape,
* installation on both Claude turn shapes + the exemption for batch runs,
* the agent_loop gate for non-Claude providers,
* the persistent session resets the budget per turn.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import foreground_budget as fb  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("BUDGET", "GRACE_CALLS", "IDLE_RESET_S"):
        for pre in ("NEO_", "ECHO_"):
            monkeypatch.delenv(f"{pre}TURN_FOREGROUND_{k}", raising=False)
    monkeypatch.delenv("NEO_TURN_FOREGROUND_BUDGET_S", raising=False)
    monkeypatch.delenv("ECHO_TURN_FOREGROUND_BUDGET_S", raising=False)


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def _bash(cmd):
    return ("Bash", {"command": cmd})


# --------------------------------------------------------------- classifier

@pytest.mark.parametrize("cmd", [
    "neo detach launch build -- make all",
    "neo detach status build",
    "neo detach rearm build",
    "python3 tools/detach.py launch t -- pytest -q",
    "/srv/anyrepo/tools/detach.py status t",
    "python3 /x/tools/neo_cli.py detach launch t -- ./run.sh",
    "cd /tmp/ws && neo detach launch t -- ./run.sh",
    "neo detach launch t -- bash -c 'make && make test; echo done'",
])
def test_detach_is_a_handoff(cmd):
    assert fb.classify(*_bash(cmd)) == fb.HANDOFF


@pytest.mark.parametrize("cmd", [
    "cat .echo-jobs/t/log", "tail -n 50 .echo-jobs/t/log", "ls -la", "pwd",
    "git status", "git log --oneline -5", "git -C /w status", "wc -l f",
    "cd /w && git status", "cd /w && cd sub && ls", "ps aux", "pgrep -f x",
    "head -c 100 'a file'",
])
def test_status_checks(cmd):
    assert fb.classify(*_bash(cmd)) == fb.STATUS


@pytest.mark.parametrize("cmd", [
    # Plain work.
    "pytest -q", "npm run build", "python3 x.py", "git commit -m x", "git push",
    "sed -i s/a/b/ f", "rm -rf build", "",
    # Smuggling after an allowed command.
    "ls; pytest", "ls | xargs rm", "cat f > g", "cat < f", "ls & pytest",
    "ls || pytest", "ls && pytest", "cat $(pytest)", "cat `pytest`",
    'cat "$(pytest)"', "ls\npytest", "(ls)", "ls \\\npytest",
    "cat 'unbalanced", "ls && && ls", "ls &&",
    # A blocking read is not a status check.
    "tail -f log", "tail -F log", "tail --follow log", "tail -nf 5 log",
    # Leading segments may only be cd.
    "export X=1 && ls", "nohup pytest", "timeout 900 pytest",
    # detach with a non-handoff op, or detach smuggled after work.
    "neo detach kill t", "pytest && neo detach launch t -- x",
])
def test_work_and_smuggling_is_work(cmd):
    assert fb.classify(*_bash(cmd)) == fb.WORK


def test_single_quoted_substitution_is_inert():
    assert fb.classify(*_bash("cat 'a$(b)'")) == fb.STATUS


@pytest.mark.parametrize("name,kind", [
    ("TodoWrite", fb.META), ("ToolSearch", fb.META),
    ("Read", fb.STATUS), ("Glob", fb.STATUS), ("read_file", fb.STATUS),
    ("Edit", fb.WORK), ("Write", fb.WORK), ("Grep", fb.WORK),
    ("WebFetch", fb.WORK), ("Agent", fb.WORK), ("Task", fb.WORK),
    ("mcp__x__y", fb.WORK), ("write_file", fb.WORK),
])
def test_tool_names(name, kind):
    assert fb.classify(name, {}) == kind


# --------------------------------------------------------------- the timer

def test_budget_inside_then_refused_then_handoff_allowed(tmp_path):
    clk = Clock()
    b = fb.TurnBudget(budget_s=60, grace=2, idle_reset_s=600, clock=clk,
                      workspace=str(tmp_path))
    assert b.check("Edit", {}) is None           # first call anchors
    clk.t += 59
    assert b.check("Bash", {"command": "pytest"}) is None
    clk.t += 2                                   # 61s in
    why = b.check("Bash", {"command": "pytest"})
    assert why and why.startswith("REFUSED (foreground limit")
    assert "neo detach launch" in why and "reply to the user NOW" in why
    # The way out is never refused.
    assert b.check("Bash", {"command": "neo detach launch t -- pytest"}) is None
    assert b.check("TodoWrite", {}) is None
    # Status checks: exactly `grace` of them.
    assert b.check("Read", {"file_path": "x"}) is None
    assert b.check("Bash", {"command": "git status"}) is None
    third = b.check("Read", {"file_path": "x"})
    assert third and "used all your read-only status checks" in third
    assert b.refusals == 2
    # Logged to the workspace.
    log = (tmp_path / ".claude" / fb.LOG_NAME).read_text().splitlines()
    assert len(log) == 2


def test_start_turn_resets_everything():
    clk = Clock()
    b = fb.TurnBudget(budget_s=60, grace=0, idle_reset_s=0, clock=clk)
    b.check("Edit", {})
    clk.t += 100
    assert b.check("Edit", {}) is not None
    b.start_turn()
    assert b.elapsed() == 0.0
    assert b.check("Edit", {}) is None
    clk.t += 30
    assert b.check("Edit", {}) is None


def test_idle_gap_starts_a_fresh_budget():
    clk = Clock()
    b = fb.TurnBudget(budget_s=60, grace=0, idle_reset_s=600, clock=clk)
    b.check("Edit", {})
    clk.t += 61
    assert b.check("Edit", {}) is not None
    clk.t += 601                                 # nothing for 10 min
    assert b.check("Edit", {}) is None


def test_model_think_time_counts_as_silence():
    """The clock is wall time from the first call, not summed tool time."""
    clk = Clock()
    b = fb.TurnBudget(budget_s=60, grace=0, idle_reset_s=600, clock=clk)
    b.check("Read", {})
    clk.t += 45
    b.check("Read", {})
    clk.t += 45                                  # 90s of wall clock
    assert b.check("Edit", {}) is not None


def test_zero_budget_is_off(monkeypatch):
    b = fb.TurnBudget(budget_s=0, clock=Clock())
    assert b.check("Edit", {}) is None
    monkeypatch.setenv("NEO_TURN_FOREGROUND_BUDGET_S", "0")
    assert fb.enabled() is False


def test_config_knobs_and_defaults(monkeypatch):
    assert fb.budget_seconds() == 60.0
    assert fb.grace_calls() == 6
    assert fb.idle_reset_seconds() == 600.0
    assert fb.enabled() is True
    monkeypatch.setenv("NEO_TURN_FOREGROUND_BUDGET_S", "90")
    monkeypatch.setenv("NEO_TURN_FOREGROUND_GRACE_CALLS", "2")
    assert fb.budget_seconds() == 90.0 and fb.grace_calls() == 2
    monkeypatch.setenv("NEO_TURN_FOREGROUND_BUDGET_S", "banana")
    assert fb.budget_seconds() == 60.0


def test_exempt_turns_it_off_inside_only():
    assert fb.enabled()
    with fb.exempt("automation"):
        assert not fb.enabled()
        assert fb.exempt_reason() == "automation"
    assert fb.enabled()


def test_internal_error_fails_open(monkeypatch, caplog):
    clk = Clock()
    b = fb.TurnBudget(budget_s=60, grace=0, idle_reset_s=0, clock=clk)
    b.check("Edit", {})
    clk.t += 100

    def boom(*a, **k):
        raise RuntimeError("classifier bug")

    monkeypatch.setattr(fb, "classify", boom)
    with caplog.at_level("ERROR"):
        assert b.check("Edit", {}) is None
    assert any("fail open" in r.getMessage() for r in caplog.records)


def test_hook_deny_shape():
    clk = Clock()
    b = fb.TurnBudget(budget_s=60, grace=0, idle_reset_s=0, clock=clk)
    cb = fb.hook_callback(b)
    call = {"tool_name": "Bash", "tool_input": {"command": "pytest"}}
    first = asyncio.run(cb(call, None, None))
    # Inside the budget: allowed (at most its timeout is clamped, never denied).
    assert "permissionDecision" not in first.get("hookSpecificOutput", {})
    clk.t += 61
    out = asyncio.run(cb(call, None, None))
    hso = out["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse"
    assert hso["permissionDecision"] == "deny"
    assert hso["permissionDecisionReason"].startswith("REFUSED (foreground limit")
    ok = {"tool_name": "Bash", "tool_input": {"command": "neo detach launch t -- x"}}
    assert asyncio.run(cb(ok, None, None)) == {}
    # Garbage input never raises.
    garbage = asyncio.run(cb(None, None, None))
    assert garbage == {} or garbage["hookSpecificOutput"]["permissionDecision"] == "deny"


# --------------------------------------------------------------- installation

def _fg_hooks(opts):
    out = []
    for m in (opts.hooks or {}).get("PreToolUse", []):
        for h in m.hooks:
            if getattr(h, "__name__", "") == "_on_pre_tool_use" and \
                    "foreground_budget" in (h.__module__ or ""):
                out.append((m, h))
    return out


def test_engine_installs_the_budget_on_both_turn_shapes(tmp_path):
    from neo.core import engine
    for persistent in (False, True):
        opts = engine.build_claude_options(workspace=tmp_path, requester=None,
                                           store=None, system_job="triage", task_number=1,
                                           persistent=persistent)
        hooks = _fg_hooks(opts)
        assert len(hooks) == 1, persistent
        assert hooks[0][0].matcher is None  # every tool


def test_engine_uses_the_callers_budget(tmp_path):
    """The session passes its own TurnBudget so it can reset it per turn."""
    from neo.core import engine
    clk = Clock()
    mine = fb.TurnBudget(budget_s=60, grace=0, idle_reset_s=0, clock=clk)
    opts = engine.build_claude_options(workspace=tmp_path, requester=None,
                                       store=None, system_job="triage", task_number=1,
                                       persistent=True, foreground_budget=mine)
    (_, cb), = _fg_hooks(opts)
    call = {"tool_name": "Edit", "tool_input": {}}
    asyncio.run(cb(call, None, None))
    clk.t += 61
    assert asyncio.run(cb(call, None, None))["hookSpecificOutput"][
        "permissionDecision"] == "deny"
    assert mine.refusals == 1


def test_engine_skips_the_hook_for_exempt_and_disabled(tmp_path, monkeypatch):
    from neo.core import engine
    with fb.exempt("triage"):
        opts = engine.build_claude_options(workspace=tmp_path, requester=None,
                                           store=None, system_job="triage", task_number=1)
    assert _fg_hooks(opts) == []
    monkeypatch.setenv("NEO_TURN_FOREGROUND_BUDGET_S", "0")
    opts = engine.build_claude_options(workspace=tmp_path, requester=None,
                                       store=None, system_job="triage", task_number=1)
    assert _fg_hooks(opts) == []


def test_super_admins_are_not_exempt(tmp_path):
    """Avery is the one who hit it: the requester's role does not matter."""
    from neo.core import engine
    opts = engine.build_claude_options(workspace=tmp_path,
                                       requester="avery@org7.example",
                                       store=_NoSeatStore(), task_number=1)
    assert len(_fg_hooks(opts)) == 1


def test_batch_runs_are_exempt():
    """Automations and triage have no human waiting: every run is exempt."""
    import re
    auto = (ROOT / "neo/web/automations.py").read_text()
    assert "def _run_batch(" in auto and 'exempt("automation")' in auto
    # The wrapper's own call is the only bare runner.run left.
    assert re.findall(r"(?<![\w.])runner\.run\(", auto) == ["runner.run("]
    tri = (ROOT / "neo/domain/triage.py").read_text()
    assert 'exempt("triage")' in tri
    calls = re.findall(r"\n( *)(?:result = )?run_claude\(", tri)
    assert calls, "expected run_claude call sites in triage.py"
    for m in re.finditer(r"\n( *)result = run_claude\(", tri):
        before = tri[:m.start()].rsplit("\n", 1)[-1]
        assert before.strip() == "with _batch_turn():", before


def test_triage_batch_context_really_exempts():
    from neo.domain import triage
    with triage._batch_turn():
        assert not fb.enabled()
    assert fb.enabled()


def test_automation_batch_wrapper_really_exempts(monkeypatch):
    from neo.web import automations
    seen = []

    class R:
        @staticmethod
        def run(**kw):
            seen.append(fb.enabled())
            return "ok"

    assert automations._run_batch(R, x=1) == "ok"
    assert seen == [False]
    assert fb.enabled()


def test_prompt_tells_the_model_about_the_limit():
    text = (ROOT / "neo/core/shared_prompts.py").read_text()
    assert "code REFUSES tool calls" in text and "neo detach launch" in text


# --------------------------------------------------------------- agent_loop

def _resp(content=None, tool_calls=None):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return {"choices": [{"message": msg}]}


def _call(call_id, name, args):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


class _Transport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.payloads = []

    def __call__(self, spec, key, payload, timeout_sec):
        self.payloads.append(payload)
        return self.responses.pop(0)


def test_agent_loop_refuses_foreground_work_past_the_budget(monkeypatch, tmp_path):
    from neo.core import agent_loop, providers
    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "1")
    monkeypatch.setattr(agent_loop, "tool_policy", lambda u, s: agent_loop.OPEN)
    monkeypatch.setattr(providers, "_api_key", lambda p, u=None: "sk-test")

    clk = Clock()

    def ticking():
        clk.t += 100      # every tool call lands 100s after the previous
        return clk.t

    monkeypatch.setattr(agent_loop, "_foreground_budget",
                        lambda tn, ws: fb.TurnBudget(budget_s=60, grace=0,
                                                     idle_reset_s=0, clock=ticking))
    transport = _Transport([
        _resp(tool_calls=[_call("c1", "bash", {"command": "echo one > a.txt"})]),
        _resp(tool_calls=[_call("c2", "bash", {"command": "echo two > b.txt"})]),
        _resp(content="Handing off."),
    ])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="BASE", context_prompt="do it",
        workspace=tmp_path, user="avery@org7.example", store=object())
    assert (tmp_path / "a.txt").exists()          # inside the budget: ran
    assert not (tmp_path / "b.txt").exists()      # past it: refused
    tool_msgs = [m for m in transport.payloads[2]["messages"] if m["role"] == "tool"]
    assert tool_msgs[-1]["content"].startswith("REFUSED (foreground limit")
    # Refused and nothing handed off: the reply says so out loud.
    assert out.final_text.startswith("Handing off.")
    assert "foreground limit" in out.final_text and "refused and not run" in out.final_text


def test_agent_loop_budget_factory_respects_exempt(tmp_path):
    from neo.core import agent_loop
    assert isinstance(agent_loop._foreground_budget(1, tmp_path), fb.TurnBudget)
    with fb.exempt("automation"):
        assert agent_loop._foreground_budget(1, tmp_path) is None


# --------------------------------------------------------------- the session

def test_session_resets_the_budget_per_turn(monkeypatch, tmp_path):
    """A persistent session keeps its hooks for its whole life: the budget
    must restart at every turn, or turn 2 would inherit turn 1's clock."""
    pytest.importorskip("pytest_asyncio")
    import neo.web.neo_session as es
    from neo.web.tests.test_neo_session import (FakeClient, FakeStore,
                                                 _assistant, _result, _task)
    monkeypatch.setenv("ECHO_SESSION_WORKER", "1")
    monkeypatch.setattr(es, "_workspace_for",
                        lambda task: tmp_path / f"task-{task['task_number']}")

    async def scenario():
        fake = FakeClient(auto_replies=[[_assistant("one"), _result("one")]])
        made = []
        mgr = es.SessionManager(client_factory=lambda o: (made.append(o), fake)[1])
        store = FakeStore()
        await mgr.submit_turn(store, _task(7), "first", "SYS")
        sess = mgr.sessions[7]
        assert isinstance(sess.fg_budget, fb.TurnBudget)
        # The session's own budget is the one wired into the hook.
        (_, cb), = _fg_hooks(made[0])
        for _ in range(200):
            if sess.state == "idle" and sess.current is None:
                break
            await asyncio.sleep(0.005)

        # Dispatch reset: a stale clock from turn 1 is cleared when turn 2 opens.
        sess.fg_budget._first = 1.0
        sess.fg_budget._grace_used = 5
        await mgr.submit_turn(store, _task(7), "second", "SYS")   # stays open
        assert sess.fg_budget._first is None and sess.fg_budget._grace_used == 0

        # Result reset: work during turn 2, then its ResultMessage lands.
        sess.fg_budget._first = 2.0
        fake.feed(_assistant("two"), _result("two"))
        for _ in range(200):
            if sess.state == "idle" and sess.current is None:
                break
            await asyncio.sleep(0.005)
        assert sess.fg_budget._first is None
        return cb, sess.fg_budget

    cb, budget = asyncio.run(scenario())
    assert cb is not None and budget is not None


class _NoSeatStore:
    """No seat for this person: an answer, not a store outage."""
    def get_user(self, email):  # the router checks the requester is a user (4158 r3)
        return {"email": email}

    def get_user_settings(self, who): return {}
    def get_seat_token(self, who): return None
    def seat_status(self, who): return {}


def test_neo_vm_steps_are_pane_steps_and_pilot_is_a_handoff():
    """`Neo vm` mirrors `neo pane` past the 60s budget."""
    def c(cmd):
        return fb.classify("Bash", {"command": cmd})
    assert c("neo vm click 10 20") == fb.PANE
    assert c("neo vm new-tab https://example.com/") == fb.PANE
    assert c("neo vm lease --why sign-in --wait 20") == fb.PANE
    assert c("python3 /srv/x/tools/neo_vm.py screenshot") == fb.PANE
    assert c('neo vm pilot "sign in"') == fb.HANDOFF
    assert c("neo vm --help") == fb.WORK
    assert c("neo vm rm -rf /") == fb.WORK
    assert c("neo pane click 1 2") == fb.PANE
