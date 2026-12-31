"""Foreground limit follow-up: the Bash TIMEOUT CLAMP (t3710 item 2).

The limit refuses the NEXT call once the budget is spent, but one long call
started inside the budget used to run to its own timeout (default 120s, max
600s). Now an allowed Bash call's timeout is capped at what is left of the
budget (never below the floor, never raising a smaller timeout), and a
clamped call that times out is explained to the model as the foreground
limit, with the `neo detach launch` way out. Pinned here:

* the clamp math (default / given / floor / never-raise / 600s max),
* what is never clamped (hand-off, background, non-Bash, disabled),
* fail-OPEN,
* the SDK hook's updatedInput shape (NO permissionDecision: it must not
  bypass any other guard) and the PostToolUseFailure note,
* both hooks installed on both Claude turn shapes,
* the agent_loop's bash really gets cut and says why.

The bundled CLI honouring updatedInput was verified by a live smoke
; a unit test cannot prove that.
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
    for k in ("BUDGET_S", "GRACE_CALLS", "IDLE_RESET_S", "CLAMP_FLOOR_S"):
        for pre in ("NEO_", "ECHO_"):
            monkeypatch.delenv(f"{pre}TURN_FOREGROUND_{k}", raising=False)


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def _budget(clk, budget_s=60):
    return fb.TurnBudget(budget_s=budget_s, grace=6, idle_reset_s=0, clock=clk)


def _started(clk, elapsed, budget_s=60):
    """A budget whose clock started ``elapsed`` seconds ago."""
    b = _budget(clk, budget_s)
    assert b.check("Read", {}) is None
    clk.t += elapsed
    return b


# --------------------------------------------------------------- clamp math

def test_no_timeout_given_is_treated_as_the_120s_default():
    clk = Clock()
    b = _started(clk, 10)
    assert b.clamp_timeout_s("Bash", {"command": "pytest"}) == 50


def test_long_timeout_is_capped_to_the_remaining_budget():
    clk = Clock()
    b = _started(clk, 10)
    assert b.clamp_timeout_s("Bash", {"command": "pytest", "timeout": 600000}) == 50


def test_smaller_timeout_is_never_raised():
    clk = Clock()
    b = _started(clk, 10)
    assert b.clamp_timeout_s("Bash", {"command": "pytest", "timeout": 30000}) is None
    assert b.clamp_timeout_s("Bash", {"command": "pytest", "timeout": 50000}) is None


def test_tool_max_of_600s_counts_as_the_effective_timeout():
    """A 900s request really runs at most 600s (the tool's own cap), so with
    an 800s budget there is nothing to clamp."""
    clk = Clock()
    b = _started(clk, 0, budget_s=800)
    assert b.clamp_timeout_s("Bash", {"command": "x", "timeout": 900000}) is None
    assert b.clamp_timeout_s("bash", {"command": "x", "timeout_sec": 900}) is None


def test_floor_near_and_past_the_budget():
    clk = Clock()
    b = _started(clk, 58)
    assert b.clamp_timeout_s("Bash", {"command": "pytest"}) == fb.DEFAULT_CLAMP_FLOOR_S
    # a status check allowed in grace past the budget still gets the floor
    clk.t += 100
    assert b.clamp_timeout_s("Bash", {"command": "ps aux"}) == fb.DEFAULT_CLAMP_FLOOR_S
    # ...and a timeout already under the floor is left alone
    assert b.clamp_timeout_s("Bash", {"command": "ps", "timeout": 5000}) is None


def test_floor_is_configurable(monkeypatch):
    monkeypatch.setenv("NEO_TURN_FOREGROUND_CLAMP_FLOOR_S", "30")
    clk = Clock()
    b = _started(clk, 55)
    assert b.clamp_timeout_s("Bash", {"command": "pytest"}) == 30
    monkeypatch.setenv("NEO_TURN_FOREGROUND_CLAMP_FLOOR_S", "junk")
    assert b.clamp_timeout_s("Bash", {"command": "pytest"}) == fb.DEFAULT_CLAMP_FLOOR_S


def test_agent_loop_bash_uses_timeout_sec_in_seconds():
    clk = Clock()
    b = _started(clk, 20)
    assert b.clamp_timeout_s("bash", {"command": "pytest"}) == 40
    assert b.clamp_timeout_s("bash", {"command": "pytest", "timeout_sec": 600}) == 40
    assert b.clamp_timeout_s("bash", {"command": "pytest", "timeout_sec": 30}) is None
    assert fb.clamped_input("bash", {"command": "x"}, 40) == {"command": "x",
                                                             "timeout_sec": 40}
    assert fb.clamped_input("Bash", {"command": "x", "description": "d"}, 40) == {
        "command": "x", "description": "d", "timeout": 40000}


# --------------------------------------------------------------- never clamped

def test_handoff_background_and_other_tools_are_not_clamped():
    clk = Clock()
    b = _started(clk, 50)
    assert b.clamp_timeout_s("Bash", {"command": "neo detach launch t -- make"}) is None
    assert b.clamp_timeout_s("Bash", {"command": "pytest",
                                      "run_in_background": True}) is None
    for name in ("Read", "Edit", "Grep", "WebFetch", "mcp__x__y"):
        assert b.clamp_timeout_s(name, {"timeout": 600000}) is None


def test_disabled_and_before_first_call_are_not_clamped():
    clk = Clock()
    off = fb.TurnBudget(budget_s=0, grace=0, idle_reset_s=0, clock=clk)
    off.check("Read", {})
    assert off.clamp_timeout_s("Bash", {"command": "pytest"}) is None
    fresh = _budget(clk)
    assert fresh.clamp_timeout_s("Bash", {"command": "pytest"}) is None


def test_clamp_fails_open(monkeypatch, caplog):
    clk = Clock()
    b = _started(clk, 10)
    monkeypatch.setattr(fb, "classify", lambda *a: 1 / 0)
    with caplog.at_level("ERROR", logger="foreground_budget"):
        assert b.clamp_timeout_s("Bash", {"command": "pytest"}) is None
    assert any("not clamping" in r.getMessage() for r in caplog.records)


# --------------------------------------------------------------- SDK hooks

def test_hook_clamps_with_updated_input_and_no_permission_decision():
    clk = Clock()
    b = _budget(clk)
    clamped: dict = {}
    cb = fb.hook_callback(b, clamped)
    call = {"tool_name": "Bash",
            "tool_input": {"command": "pytest -q", "timeout": 600000,
                           "description": "tests"}}
    out = asyncio.run(cb(call, "toolu_1", None))
    hso = out["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse"
    # NO allow: an allow would skip the permission system for other guards.
    assert "permissionDecision" not in hso
    assert hso["updatedInput"] == {"command": "pytest -q", "timeout": 60000,
                                   "description": "tests"}
    assert clamped == {"toolu_1": 60}
    # an already-short timeout: untouched, nothing recorded
    short = {"tool_name": "Bash", "tool_input": {"command": "ls", "timeout": 5000}}
    assert asyncio.run(cb(short, "toolu_2", None)) == {}
    assert "toolu_2" not in clamped


def test_hook_still_denies_past_the_budget():
    clk = Clock()
    b = fb.TurnBudget(budget_s=60, grace=0, idle_reset_s=0, clock=clk)
    cb = fb.hook_callback(b, {})
    call = {"tool_name": "Bash", "tool_input": {"command": "pytest"}}
    asyncio.run(cb(call, "a", None))
    clk.t += 61
    hso = asyncio.run(cb(call, "b", None))["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert "updatedInput" not in hso


def test_failure_hook_explains_a_clamped_timeout_only():
    clamped = {"toolu_1": 42.0, "toolu_2": 42.0}
    fcb = fb.failure_hook_callback(clamped)
    timed_out = {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
                 "error": "Exit code 143\nCommand timed out after 42s"}
    out = asyncio.run(fcb(timed_out, "toolu_1", None))
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUseFailure"
    assert "foreground limit" in ctx and "42s" in ctx
    assert "neo detach launch" in ctx
    assert "toolu_1" not in clamped                       # consumed
    # a clamped call that failed on its own: no blame on the limit
    own = dict(timed_out, error="Exit code 1\nFAILED tests/test_x.py")
    assert asyncio.run(fcb(own, "toolu_2", None)) == {}
    # a call we never clamped that timed out: not ours to explain
    assert asyncio.run(fcb(timed_out, "toolu_9", None)) == {}
    assert asyncio.run(fcb(None, None, None)) == {}       # never raises


def test_clamp_registry_is_bounded():
    clk = Clock()
    clamped = {str(i): 1.0 for i in range(300)}
    cb = fb.hook_callback(_budget(clk), clamped)
    asyncio.run(cb({"tool_name": "Bash", "tool_input": {"command": "pytest"}},
                   "new", None))
    assert len(clamped) == 1 and "new" in clamped


def _hooks(opts, event, fn_name):
    return [(m, h) for m in (opts.hooks or {}).get(event, []) for h in m.hooks
            if getattr(h, "__name__", "") == fn_name
            and "foreground_budget" in (h.__module__ or "")]


def test_engine_installs_clamp_and_failure_hooks_on_both_turn_shapes(tmp_path):
    from neo.core import engine
    for persistent in (False, True):
        opts = engine.build_claude_options(workspace=tmp_path, requester=None,
                                           store=None, system_job="triage", task_number=1,
                                           persistent=persistent)
        (pm, pre), = _hooks(opts, "PreToolUse", "_on_pre_tool_use")
        (fm, fail), = _hooks(opts, "PostToolUseFailure", "_on_failure")
        assert pm.matcher is None and fm.matcher is None
        # the two hooks share one registry: a clamp in PreToolUse is what
        # the failure hook explains
        call = {"tool_name": "Bash", "tool_input": {"command": "pytest"}}
        assert "updatedInput" in asyncio.run(pre(call, "t1", None))["hookSpecificOutput"]
        out = asyncio.run(fail({"error": "Command timed out after 60s"}, "t1", None))
        assert "foreground limit" in out["hookSpecificOutput"]["additionalContext"]


def test_engine_installs_no_failure_hook_when_off(tmp_path, monkeypatch):
    from neo.core import engine
    monkeypatch.setenv("NEO_TURN_FOREGROUND_BUDGET_S", "0")
    opts = engine.build_claude_options(workspace=tmp_path, requester=None,
                                       store=None, system_job="triage", task_number=1)
    assert _hooks(opts, "PostToolUseFailure", "_on_failure") == []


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


def test_agent_loop_cuts_a_long_bash_call_and_says_why(monkeypatch, tmp_path):
    from neo.core import agent_loop, providers
    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "1")
    monkeypatch.setenv("NEO_TURN_FOREGROUND_CLAMP_FLOOR_S", "1")
    monkeypatch.setattr(agent_loop, "tool_policy", lambda u, s: agent_loop.OPEN)
    monkeypatch.setattr(providers, "_api_key", lambda p, u=None: "sk-test")
    monkeypatch.setattr(agent_loop, "_foreground_budget",
                        lambda tn, ws: fb.TurnBudget(budget_s=1, grace=0,
                                                     idle_reset_s=0))
    transport = _Transport([
        _resp(tool_calls=[_call("c1", "bash", {
            "command": "sleep 8; echo late > late.txt", "timeout_sec": 600})]),
        _resp(content="Handing off."),
    ])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="BASE", context_prompt="do it",
        workspace=tmp_path, user="avery@org7.example", store=object())
    assert not (tmp_path / "late.txt").exists()
    tool_msgs = [m for m in transport.payloads[1]["messages"] if m["role"] == "tool"]
    content = tool_msgs[-1]["content"]
    assert content.startswith("error: command timed out after 1s")
    assert "Cut short by the foreground limit" in content
    assert "neo detach launch" in content
    assert out.final_text == "Handing off."


def test_agent_loop_short_call_unchanged(monkeypatch, tmp_path):
    from neo.core import agent_loop, providers
    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "1")
    monkeypatch.setattr(agent_loop, "tool_policy", lambda u, s: agent_loop.OPEN)
    monkeypatch.setattr(providers, "_api_key", lambda p, u=None: "sk-test")
    transport = _Transport([
        _resp(tool_calls=[_call("c1", "bash", {"command": "echo hi"})]),
        _resp(content="ok"),
    ])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="BASE", context_prompt="do it",
        workspace=tmp_path, user="avery@org7.example", store=object())
    tool_msgs = [m for m in transport.payloads[1]["messages"] if m["role"] == "tool"]
    assert tool_msgs[-1]["content"] == "exit=0\nhi\n"
    assert "foreground limit" not in tool_msgs[-1]["content"]
