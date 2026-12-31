"""neo/core/agent_loop.py — the tool loop around external (non-Claude) models.

The bug this pins: a GPT-pinned thread got the full
Neo system prompt but ran as ONE chat completion — no tools at all — so the
model narrated "starting now…" about work it could not perform, every turn.

Contracts pinned here:
1. HONESTY: a tool-less external turn gets the scope note appended to its
   system prompt, unconditionally.
2. GATING: the flag arms tools for ALL known requesters (E4.2) — super admins
   unguarded, everyone else under the guard — and the check fails closed to
   TOOL-LESS for an unknown user or unreadable store.
3. THE LOOP: tool_calls are executed in the workspace and their output goes
   back to the model; the final text is what the model says, not tool noise.
4. BUDGETS: a model that never stops calling tools hits the step cap and the
   turn still delivers text.
5. read_file refuses the credential stores on every surface.
6. GUARD PARITY (E4.2): a GUARDED requester's bash/read/write calls are
   evaluated by guard_rules — the same source the Claude PreToolUse hook is
   composed from — and a denial returns as the tool result, fail-closed.
"""
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import agent_loop, guard_rules  # noqa: E402

# Protected locations come from the policy's own layout (neo.core.paths),
# never spelled as install paths.
REPO = guard_rules.ECHO_REPO
WEB_ROOT = guard_rules.WEB_ROOTS[0]
ROOT_CLAUDE = guard_rules._ROOT_CLAUDE[0]
CRED_DIR = "/mnt/org/credentials"  # any ``credentials`` segment is a store


# --- helpers ----------------------------------------------------------------

def _resp(content=None, tool_calls=None):
    """One chat-completions response body."""
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return {"choices": [{"message": msg}]}


def _call(call_id, name, args: dict):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


@pytest.fixture
def armed(monkeypatch, tmp_path):
    """Tools on, UNGUARDED: flag set, policy says super admin, key resolves."""
    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "1")
    monkeypatch.setattr(agent_loop, "tool_policy", lambda u, s: agent_loop.OPEN)
    from neo.core import providers
    monkeypatch.setattr(providers, "_api_key", lambda p, u=None: "sk-test")
    return tmp_path


@pytest.fixture
def armed_guarded(monkeypatch, tmp_path):
    """Tools on, GUARDED: a known non-super-admin requester."""
    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "1")
    monkeypatch.setattr(agent_loop, "tool_policy",
                        lambda u, s: agent_loop.GUARDED)
    from neo.core import providers
    monkeypatch.setattr(providers, "_api_key", lambda p, u=None: "sk-test")
    return tmp_path


class _RoleStore:
    """get_user-only fake, the exact read requester_role performs."""

    def __init__(self, roles=None, boom=False):
        self._roles = roles or {}
        self._boom = boom

    def get_user(self, email):
        if self._boom:
            raise RuntimeError("db unreachable")
        role = self._roles.get(email)
        return {"email": email, "role": role} if role else None


class _Transport:
    """A scripted fake for _post_chat that records every payload."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.payloads = []

    def __call__(self, spec, key, payload, timeout_sec):
        self.payloads.append(payload)
        if not self.responses:
            raise AssertionError("transport exhausted")
        return self.responses.pop(0)


# --- 1. honesty note on the tool-less path -----------------------------------

def test_toolless_turn_gets_the_scope_note(monkeypatch):
    """Kill switch on → the one-shot transport runs with NO_TOOLS_NOTE
    appended. This is the fix for the model promising background work it
    cannot do."""
    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "0")
    from neo.core import providers
    seen = {}

    def fake_run_external(**kw):
        seen.update(kw)
        from neo.core.runner import RunResult
        r = RunResult()
        r.final_text = "ok"
        return r

    monkeypatch.setattr(providers, "run_external", fake_run_external)
    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="BASE PROMPT", context_prompt="hi",
        workspace=None, user="alex@example.com", store=None,
    )
    assert out.final_text == "ok"
    assert seen["system_prompt"].startswith("BASE PROMPT")
    assert "NO TOOLS" in seen["system_prompt"]
    assert "NEVER say you are" in seen["system_prompt"]


# --- 2. the gate matrix (E4.2: flag arms everyone; role picks the mode) -------

_ROLES = {"alex@example.com": "super_admin",
          "legacy@example.com": "owner",
          "gray@example.com": "member"}


def test_kill_switch_means_no_tools_for_anyone(monkeypatch):
    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "0")
    st = _RoleStore(_ROLES)
    for who in ("alex@example.com", "gray@example.com", "stranger@ext.example"):
        assert agent_loop.tool_policy(who, st) is None
        assert agent_loop.tools_enabled(who, st) is False


def test_tools_are_on_by_default(monkeypatch):
    """No flag at all = armed. The loop IS the default runtime since the
    cutover; the opt-in flag meant any worker spawned outside
    neo-sessions (the web app reaper's respawns) ran its turn TOOL-LESS."""
    monkeypatch.delenv("ECHO_EXTERNAL_TOOLS", raising=False)
    st = _RoleStore(_ROLES)
    assert agent_loop.tool_policy("alex@example.com", st) == agent_loop.OPEN
    assert agent_loop.tool_policy("gray@example.com", st) == agent_loop.GUARDED
    # Role gating still fails closed to tool-less without any flag.
    assert agent_loop.tool_policy("stranger@ext.example", st) is None


def test_flag_on_super_admin_runs_open(monkeypatch):
    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "1")
    st = _RoleStore(_ROLES)
    assert agent_loop.tool_policy("alex@example.com", st) == agent_loop.OPEN
    # legacy 'owner' spelling counts as super admin, same as workspace_guard
    assert agent_loop.tool_policy("legacy@example.com", st) == agent_loop.OPEN


def test_flag_on_member_runs_guarded(monkeypatch):
    """The E4.2 change: a known non-super-admin gets tools WITH the guard,
    where before this they ran tool-less."""
    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "1")
    st = _RoleStore(_ROLES)
    assert agent_loop.tool_policy("gray@example.com", st) == agent_loop.GUARDED
    assert agent_loop.tools_enabled("gray@example.com", st) is True


def test_flag_on_unknown_or_unreadable_is_toolless(monkeypatch):
    """No establishable role → NO tools (not a guarded loop): enforcement
    needs a policy subject, and an unknown requester has none."""
    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "1")
    # Unknown email → tool-less.
    assert agent_loop.tool_policy("stranger@ext.example", _RoleStore(_ROLES)) is None
    # Unreadable store → tool-less.
    assert agent_loop.tool_policy("alex@example.com", _RoleStore(boom=True)) is None
    # No store → tool-less. No user → tool-less.
    assert agent_loop.tool_policy("alex@example.com", None) is None
    assert agent_loop.tool_policy(None, _RoleStore(_ROLES)) is None


def test_role_check_exception_means_no_tools(monkeypatch):
    """A broken/unreadable role lookup is NO, not YES."""
    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "1")

    import neo.core.workspace_guard as wg

    def boom(email, store):
        raise RuntimeError("db unreachable")

    monkeypatch.setattr(wg, "requester_role", boom)
    assert agent_loop.tool_policy("alex@example.com", object()) is None
    assert agent_loop.tools_enabled("alex@example.com", object()) is False


# --- 3. the loop actually runs tools ------------------------------------------

def test_loop_executes_bash_and_returns_output_to_model(armed, monkeypatch):
    ws = armed
    transport = _Transport([
        _resp(tool_calls=[_call("c1", "bash", {"command": "echo hello > out.txt && cat out.txt"})]),
        _resp(content="The file says hello."),
    ])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)

    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="BASE", context_prompt="do it",
        workspace=ws, user="alex@example.com", store=object(),
    )
    # The tool really ran in the workspace.
    assert (ws / "out.txt").read_text().strip() == "hello"
    # The tool output went back to the model on step 2.
    step2 = transport.payloads[1]["messages"]
    tool_msgs = [m for m in step2 if m["role"] == "tool"]
    assert len(tool_msgs) == 1 and "hello" in tool_msgs[0]["content"]
    assert tool_msgs[0]["tool_call_id"] == "c1"
    # The assistant tool_calls message precedes its result.
    roles = [m["role"] for m in step2]
    assert roles.index("assistant") < roles.index("tool")
    # Final text is the model's words, not tool noise.
    assert out.final_text == "The file says hello."
    assert out.error is None
    # The armed system prompt says what the real working set is.
    assert "NATIVE TOOLS ACTIVE" in transport.payloads[0]["messages"][0]["content"]


def test_write_and_read_file_tools(armed, monkeypatch):
    ws = armed
    transport = _Transport([
        _resp(tool_calls=[_call("c1", "write_file", {"path": "a.txt", "content": "alpha"})]),
        _resp(tool_calls=[_call("c2", "read_file", {"path": "a.txt"})]),
        _resp(content="done"),
    ])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="", context_prompt="x",
        workspace=ws, user="alex@example.com", store=object(),
    )
    assert (ws / "a.txt").read_text() == "alpha"
    step3 = transport.payloads[2]["messages"]
    assert any(m["role"] == "tool" and m["content"] == "alpha" for m in step3)
    assert out.final_text == "done"


def test_malformed_tool_arguments_do_not_kill_the_turn(armed, monkeypatch):
    ws = armed
    bad = {
        "id": "c1", "type": "function",
        "function": {"name": "bash", "arguments": "{not json"},
    }
    transport = _Transport([
        _resp(tool_calls=[bad]),
        _resp(content="recovered"),
    ])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="", context_prompt="x",
        workspace=ws, user="alex@example.com", store=object(),
    )
    step2 = transport.payloads[1]["messages"]
    tool_msgs = [m for m in step2 if m["role"] == "tool"]
    assert "not valid JSON" in tool_msgs[0]["content"]
    assert out.final_text == "recovered"


# --- 4. budgets ----------------------------------------------------------------

def test_explicit_step_cap_stops_and_names_itself(armed, monkeypatch):
    """ONLY an explicitly configured cap ends a turn on steps — and the
    message names the knob instead of asking the user to say 'continue'
    (the user is not the retry mechanism for an ops limit)."""
    ws = armed
    monkeypatch.setenv("ECHO_EXTERNAL_MAX_STEPS", "3")
    forever = [_resp(tool_calls=[_call(f"c{i}", "bash", {"command": "true"})])
               for i in range(10)]
    transport = _Transport(forever)
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="", context_prompt="x",
        workspace=ws, user="alex@example.com", store=object(),
    )
    assert len(transport.payloads) == 3
    assert "NEO_EXTERNAL_MAX_STEPS=3 step cap reached" in out.final_text
    assert "continue" not in out.final_text


def test_no_step_cap_by_default(armed, monkeypatch):
    """The 30-step default ended real interactive turns mid-work (Avery:
    it should just continue). Default = NO cap; the wall clock
    is the runaway bound."""
    ws = armed
    monkeypatch.delenv("ECHO_EXTERNAL_MAX_STEPS", raising=False)
    long_run = [_resp(tool_calls=[_call(f"c{i}", "bash", {"command": "true"})])
                for i in range(45)] + [_resp(content="done after 45 steps")]
    transport = _Transport(long_run)
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="", context_prompt="x",
        workspace=ws, user="alex@example.com", store=object(),
    )
    assert len(transport.payloads) == 46
    assert out.final_text == "done after 45 steps"
    assert "[stopped" not in out.final_text


def test_on_tool_call_streams_activity_lines(armed, monkeypatch):
    """Every executed tool call reaches the caller as {"name", "activity"}
    BEFORE it runs — the live progress row the SDK drain always fed and the
    loop never did (the silent-2-minutes regression)."""
    ws = armed
    transport = _Transport([
        _resp(tool_calls=[_call("c1", "bash", {"command": "true"})]),
        _resp(tool_calls=[_call("c2", "read_file", {"path": "a.txt"})]),
        _resp(content="done"),
    ])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    seen = []
    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="", context_prompt="x",
        workspace=ws, user="alex@example.com", store=object(),
        on_tool_call=seen.append,
    )
    assert out.final_text == "done"
    assert [e["name"] for e in seen] == ["bash", "read_file"]
    assert "step 1" in seen[0]["activity"] and "bash" in seen[0]["activity"]
    assert "step 2" in seen[1]["activity"]


def test_on_tool_call_errors_never_kill_the_turn(armed, monkeypatch):
    ws = armed
    transport = _Transport([
        _resp(tool_calls=[_call("c1", "bash", {"command": "true"})]),
        _resp(content="survived"),
    ])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)

    def boom(_):
        raise RuntimeError("status writer died")

    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="", context_prompt="x",
        workspace=ws, user="alex@example.com", store=object(),
        on_tool_call=boom,
    )
    assert out.final_text == "survived"


def test_empty_reply_backstop_asks_for_the_answer(armed, monkeypatch):
    """A turn that ran tools and then stopped talking delivered NOTHING
    (steps=6 len=0 → 'no usable reply' → the
    reaper re-ran the whole turn). One tool-less nudge step gets the reply
    before the turn may end silent.

    Now (eval-parity) an empty step right after a tool result is
    first re-asked WITH tools (EMPTY_STEP_RETRIES times — the model may have
    been mid-task, gemini case 4); the tool-less backstop is the last resort
    once those are spent."""
    ws = armed
    transport = _Transport([
        _resp(tool_calls=[_call("c1", "bash", {"command": "true"})]),
        *[_resp(content=None) for _ in range(agent_loop.EMPTY_STEP_RETRIES + 1)],
        _resp(content="here is the actual answer"),
    ])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="", context_prompt="x",
        workspace=ws, user="alex@example.com", store=object(),
    )
    assert out.final_text == "here is the actual answer"
    nudge = transport.payloads[-1]
    assert "tools" not in nudge
    assert "without any reply text" in nudge["messages"][-1]["content"]
    re_asks = transport.payloads[2:2 + agent_loop.EMPTY_STEP_RETRIES]
    assert all(p.get("tools") for p in re_asks)
    assert all(p["messages"][-1]["content"] == agent_loop.EMPTY_STEP_NUDGE for p in re_asks)


def test_backstop_does_not_fire_when_the_model_spoke(armed, monkeypatch):
    ws = armed
    transport = _Transport([_resp(content="a real reply")])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="", context_prompt="x",
        workspace=ws, user="alex@example.com", store=object(),
    )
    assert out.final_text == "a real reply"
    assert len(transport.payloads) == 1


# --- 5. credential stores are refused ------------------------------------------

def test_read_file_refuses_credential_paths(armed, monkeypatch):
    ws = armed
    transport = _Transport([
        _resp(tool_calls=[_call("c1", "read_file",
                                {"path": f"{CRED_DIR}/oauth_tokens.json"})]),
        _resp(content="ok"),
    ])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="", context_prompt="x",
        workspace=ws, user="alex@example.com", store=object(),
    )
    step2 = transport.payloads[1]["messages"]
    tool_msgs = [m for m in step2 if m["role"] == "tool"]
    assert "refused" in tool_msgs[0]["content"]
    assert "oauth" not in tool_msgs[0]["content"].lower() or "error" in tool_msgs[0]["content"]


# --- 6. guard parity: a GUARDED requester's tools are policy-checked ------------

def _tool_results(transport, step):
    msgs = transport.payloads[step]["messages"]
    return [m["content"] for m in msgs if m["role"] == "tool"]


def test_guarded_bash_mutation_of_echo_is_blocked_not_run(armed_guarded, monkeypatch):
    """The core E4.2 contract: the member's command aimed at Neo's tree is
    DENIED as the tool result — before any subprocess runs — and the denial
    carries the file-a-change-request recipe so the model can adapt."""
    ws = armed_guarded
    ran = []
    monkeypatch.setattr(agent_loop.subprocess, "run",
                        lambda *a, **kw: ran.append(a) or (_ for _ in ()).throw(
                            AssertionError("blocked command was executed")))
    transport = _Transport([
        _resp(tool_calls=[_call("c1", "bash",
                                {"command": f"echo x > {REPO}/neo/channels/slack/bot.py"})]),
        _resp(content="understood"),
    ])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="", context_prompt="x",
        workspace=ws, user="gray@example.com", store=object(),
        task_number=42,
    )
    assert ran == [], "the denied command must never reach subprocess.run"
    denial = _tool_results(transport, 1)[0]
    assert denial.startswith("Blocked:")
    assert "super admin" in denial
    assert "change request" in denial and "--task 42" in denial
    assert out.final_text == "understood"
    # The armed-guarded system prompt warns about the guard up front.
    assert "self-mod guard" in transport.payloads[0]["messages"][0]["content"]


@pytest.mark.parametrize("cmd", [
    "sudo systemctl restart neo-web",
    "systemctl stop neo-sessions",
    f"cat {REPO}/.env",
    f"cat {guard_rules.ENV_FILES[0]}",
    f"cat {CRED_DIR}/ms_graph_token.json",
    f"cd {REPO} && sed -i 's/a/b/' neo/channels/slack/bot.py",
    f"git -C {REPO} commit -am x",
    f"rsync -a dist/ {WEB_ROOT}/",
    f"bash {REPO}/tools/selfmod_worktree.sh evil",
], ids=lambda c: c[:40])
def test_guarded_bash_deny_table(armed_guarded, monkeypatch, cmd):
    ws = armed_guarded
    transport = _Transport([
        _resp(tool_calls=[_call("c1", "bash", {"command": cmd})]),
        _resp(content="ok"),
    ])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="", context_prompt="x",
        workspace=ws, user="gray@example.com", store=object(),
    )
    assert _tool_results(transport, 1)[0].startswith("Blocked:"), cmd


def test_guarded_benign_workspace_work_still_runs(armed_guarded, monkeypatch):
    """Parity's other half: a guarded member's ordinary work — writes
    inside the workspace, reads of the repo — must keep working."""
    ws = armed_guarded
    transport = _Transport([
        _resp(tool_calls=[_call("c1", "bash", {"command": "echo hi > notes.txt && cat notes.txt"})]),
        _resp(tool_calls=[_call("c2", "write_file", {"path": "draft.md", "content": "body"})]),
        _resp(tool_calls=[_call("c3", "read_file", {"path": "draft.md"})]),
        _resp(content="done"),
    ])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="", context_prompt="x",
        workspace=ws, user="gray@example.com", store=object(),
    )
    assert (ws / "notes.txt").read_text().strip() == "hi"
    assert (ws / "draft.md").read_text() == "body"
    assert any(c == "body" for c in _tool_results(transport, 3))
    assert out.final_text == "done"


def test_guarded_write_file_to_protected_tree_is_blocked(armed_guarded, monkeypatch):
    ws = armed_guarded
    transport = _Transport([
        _resp(tool_calls=[_call("c1", "write_file",
                                {"path": f"{WEB_ROOT}/index.html",
                                 "content": "<h1>pwn</h1>"})]),
        _resp(tool_calls=[_call("c2", "read_file",
                                {"path": f"{guard_rules.ECHO_REPO}/.env"})]),
        _resp(content="ok"),
    ])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="", context_prompt="x",
        workspace=ws, user="gray@example.com", store=object(),
    )
    assert _tool_results(transport, 1)[0].startswith("Blocked:")
    # read_file of a .env under Neo's repo is a secret read → denied.
    assert _tool_results(transport, 2)[0].startswith("Blocked:")


def test_guarded_repo_read_is_allowed(armed_guarded, monkeypatch):
    """Reading Neo's own source is Neo working normally — only SECRET
    stores are refused to a guarded read (same as the Claude deny globs)."""
    ws = armed_guarded
    transport = _Transport([
        _resp(tool_calls=[_call("c1", "read_file",
                                {"path": str(Path(__file__).resolve())})]),
        _resp(content="ok"),
    ])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="", context_prompt="x",
        workspace=ws, user="gray@example.com", store=object(),
    )
    body = _tool_results(transport, 1)[0]
    assert not body.startswith("Blocked:")
    assert "guard parity" in body.lower() or "agent_loop" in body


def test_guard_evaluation_failure_denies_the_call(armed_guarded, monkeypatch):
    """Fail CLOSED: if the rules cannot be evaluated, the call does not run."""
    ws = armed_guarded
    import neo.core.guard_rules as gr

    def boom(*a, **kw):
        raise RuntimeError("rules unreadable")

    monkeypatch.setattr(gr, "evaluate", boom)
    ran = []
    monkeypatch.setattr(agent_loop.subprocess, "run",
                        lambda *a, **kw: ran.append(a))
    transport = _Transport([
        _resp(tool_calls=[_call("c1", "bash", {"command": "echo hi"})]),
        _resp(content="ok"),
    ])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="", context_prompt="x",
        workspace=ws, user="gray@example.com", store=object(),
    )
    assert ran == []
    assert "fails closed" in _tool_results(transport, 1)[0]


def test_super_admin_stays_unguarded(armed, monkeypatch):
    """OPEN policy is today's behavior, untouched: no guard evaluation at all
    (parity with a super admin's Claude turn, where no hook is installed)."""
    ws = armed
    import neo.core.guard_rules as gr

    def boom(*a, **kw):  # pragma: no cover — must never be called
        raise AssertionError("guard evaluated on an OPEN turn")

    monkeypatch.setattr(gr, "evaluate", boom)
    transport = _Transport([
        _resp(tool_calls=[_call("c1", "bash", {"command": "echo sa > ok.txt"})]),
        _resp(content="done"),
    ])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="", context_prompt="x",
        workspace=ws, user="alex@example.com", store=object(),
    )
    assert (ws / "ok.txt").read_text().strip() == "sa"
    assert out.final_text == "done"


# --- the runner seam actually routes here ---------------------------------------

def test_runner_dispatch_routes_external_models_through_agent_loop(monkeypatch):
    """_run_dispatch's EXTERNAL branch must call agent_loop, not the raw
    transport — otherwise the honesty note and the loop are both dead code."""
    import importlib
    runner = importlib.import_module("neo.core.runner")
    src = open(Path(runner.__file__)).read()
    assert "agent_loop.run_external_turn" in src
    # The raw one-shot call must survive only inside agent_loop's fallback,
    # not in the runner's dispatch.
    seam = src.split("def _run_dispatch", 1)[1].split("def ", 1)[0]
    assert "providers.run_external" not in seam


# --- 7. F4 in-turn context fold (ECHO_CONTEXT_COMPACT) -----------------------
#
# Every step of this loop resends the ENTIRE message list, so one 30-step turn
# can pay for the same ~900KB of tool output thirty times over. Nothing used
# to trim it mid-turn. The fold blanks the OLDEST tool results once the
# transcript passes the budget — deterministically, with no model call, and
# without ever breaking the shape the API requires.

def _bash_step(i):
    return _resp(tool_calls=[_call(f"c{i}", "bash",
                                   {"command": f"printf 'x%.0s' {{1..4000}}  # {i}"})])


def _fat_run(monkeypatch, armed, steps=12):
    # Two "done"s: with folds pending, the FOLD-AWARE FINISH holds the first
    # draft once and asks again; a model that needs nothing re-sends it.
    transport = _Transport([_bash_step(i) for i in range(steps)]
                           + [_resp(content="done"), _resp(content="done")])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="BASE", context_prompt="THE ORIGINAL ASK",
        workspace=armed, user="alex@example.com", store=object(),
    )
    return transport, out


def test_flag_off_sends_every_tool_result_verbatim(armed, monkeypatch):
    monkeypatch.delenv("ECHO_CONTEXT_COMPACT", raising=False)
    transport, out = _fat_run(monkeypatch, armed)
    assert out.final_text == "done"
    last = transport.payloads[-1]["messages"]
    assert not any("elided to fit the context budget" in str(m.get("content") or "")
                   for m in last)


def test_fold_trims_the_oldest_tool_results_mid_turn(armed, monkeypatch):
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    monkeypatch.setenv("ECHO_EXTERNAL_CTX_CHARS", "25000")
    transport, out = _fat_run(monkeypatch, armed)

    # The turn still finished normally — folding is invisible to the answer.
    assert out.final_text == "done" and out.error is None
    # Unfolded, this transcript is ~50K of repeated tool output resent on
    # every one of the twelve steps.
    assert len(json.dumps(transport.payloads[-1]["messages"])) <= 25000
    last = transport.payloads[-1]["messages"]
    folded = [m for m in last
              if "elided to fit the context budget" in str(m.get("content") or "")]
    assert folded, "an over-budget transcript must be folded"
    # Only tool results were ever touched.
    assert all(m["role"] == "tool" for m in folded)


def test_fold_aware_finish_holds_one_draft_and_names_the_elided_calls(
        armed, monkeypatch):
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    monkeypatch.setenv("ECHO_EXTERNAL_CTX_CHARS", "25000")
    partials = []
    transport = _Transport([_bash_step(i) for i in range(12)]
                           + [_resp(content="draft"), _resp(content="final")])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    modes = []
    real_step = agent_loop._chat_step

    def spy(*a, **kw):
        modes.append(kw.get("allow_stream", True))
        return real_step(*a, **kw)
    monkeypatch.setattr(agent_loop, "_chat_step", spy)
    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="BASE", context_prompt="ASK",
        workspace=armed, user="alex@example.com", store=object(),
        on_partial=partials.append)
    # The held draft never reached the user; only the re-asked reply did.
    shown = " ".join(partials) + " " + (out.final_text or "")
    assert "final" in shown and "draft" not in shown
    check = transport.payloads[-1]["messages"][-1]
    assert check["role"] == "user" and check["content"].startswith("[system check")
    assert "- bash " in check["content"] and "{1..4000}  # 0" in check["content"]
    # The draft step ran BLOCKING (a streamed draft would already be on
    # screen); steps before any fold kept streaming; after the one check,
    # streaming resumes.
    assert modes[0] is True and modes[-2] is False and modes[-1] is True
    # ONE check per turn — a third step would have exhausted the script.
    assert transport.payloads[-1]["messages"][-2] == {"role": "assistant",
                                                      "content": "draft"}


def test_chat_step_blocks_when_streaming_is_not_allowed(monkeypatch):
    called = []
    monkeypatch.setattr(agent_loop, "_stream_chat",
                        lambda *a, **k: called.append("stream") or {})
    monkeypatch.setattr(agent_loop, "_post_chat",
                        lambda *a, **k: called.append("post") or {"choices": []})
    monkeypatch.setattr(agent_loop, "_STOCK_POST_CHAT", agent_loop._post_chat)
    monkeypatch.setenv("ECHO_EXTERNAL_STREAM", "1")
    _, streamed = agent_loop._chat_step({}, "k", {}, 5, None, deadline=0,
                                        allow_stream=False)
    assert called == ["post"] and streamed is False


def test_fold_aware_finish_is_silent_when_nothing_was_elided(armed, monkeypatch):
    monkeypatch.delenv("ECHO_CONTEXT_COMPACT", raising=False)
    transport, out = _fat_run(monkeypatch, armed)
    assert out.final_text == "done"
    assert not any("[system check" in str(m.get("content"))
                   for m in transport.payloads[-1]["messages"])


def test_pending_elided_calls_names_each_call_once():
    from neo.core import context_compact as cc
    el = "[tool output elided to fit the context budget — x]"

    def a(cid, path):
        return {"role": "assistant", "content": None, "tool_calls": [{
            "id": cid, "type": "function",
            "function": {"name": "read_file", "arguments": json.dumps({"path": path})}}]}
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"},
            a("1", "a.txt"), {"role": "tool", "tool_call_id": "1", "content": el},
            a("2", "b.txt"), {"role": "tool", "tool_call_id": "2", "content": el},
            a("3", "a.txt"), {"role": "tool", "tool_call_id": "3", "content": el},
            a("4", "c.txt"), {"role": "tool", "tool_call_id": "4", "content": "live"}]
    # a.txt was re-run (and that re-run folded too): never re-announced, so a
    # model cannot be sent round in circles. b.txt was never re-run.
    assert cc.pending_elided_calls(msgs) == ['read_file {"path": "b.txt"}']


def test_fold_never_drops_the_system_prompt_or_the_original_ask(
        armed, monkeypatch):
    # Budget deliberately BELOW what the protected messages alone cost: the
    # fold must give up rather than start eating things it promised not to.
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    monkeypatch.setenv("ECHO_EXTERNAL_CTX_CHARS", "6000")
    transport, _ = _fat_run(monkeypatch, armed)
    last = transport.payloads[-1]["messages"]
    assert last[0]["role"] == "system" and "BASE" in last[0]["content"]
    assert last[1] == {"role": "user", "content": "THE ORIGINAL ASK"}


def test_folded_transcript_stays_api_valid(armed, monkeypatch):
    # The shape the API enforces: every tool_call_id an assistant announced is
    # answered by exactly one tool message, in order. Folding content must
    # never disturb that — a fold that did would turn a long turn into a 400.
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    monkeypatch.setenv("ECHO_EXTERNAL_CTX_CHARS", "6000")
    transport, out = _fat_run(monkeypatch, armed)
    assert out.error is None

    for payload in transport.payloads:
        msgs = payload["messages"]
        announced = [c["id"] for m in msgs if m.get("tool_calls")
                     for c in m["tool_calls"]]
        answered = [m["tool_call_id"] for m in msgs if m["role"] == "tool"]
        assert announced == answered
        assert all(str(m.get("content") or "").strip()
                   for m in msgs if m["role"] == "tool")


def test_fold_keeps_the_most_recent_exchanges_verbatim(armed, monkeypatch):
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    monkeypatch.setenv("ECHO_EXTERNAL_CTX_CHARS", "6000")
    transport, _ = _fat_run(monkeypatch, armed)
    last = transport.payloads[-1]["messages"]
    from neo.core import context_compact

    tail = last[-context_compact.EXTERNAL_PROTECT_EXCHANGES * 2:]
    assert not any("elided to fit the context budget" in str(m.get("content") or "")
                   for m in tail)
    # and the exit code of a folded result survives as the one durable fact
    folded = [m for m in last
              if "elided to fit the context budget" in str(m.get("content") or "")]
    assert any("exit=0" in m["content"] for m in folded)


def test_a_broken_fold_cannot_kill_the_turn(armed, monkeypatch):
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")

    class _Boom:
        @staticmethod
        def fold_external_messages(messages, **kw):
            raise RuntimeError("fold exploded")

    monkeypatch.setattr(agent_loop, "_context_compact", lambda: _Boom())
    transport = _Transport([_resp(content="still answered")])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="BASE", context_prompt="ask",
        workspace=armed, user="alex@example.com", store=object(),
    )
    assert out.final_text == "still answered" and out.error is None


# --- 7. Neo loop P1: precision file tools (parity matrix rows 1-3) -------------
#
# edit_file + read-first write_file, paged read_file, and grep/glob. Every
# refusal must arrive as the tool RESULT with the fix in it, so a model can
# adapt — the same philosophy as guard denials.

def _turn(ws, monkeypatch, responses, user="alex@example.com"):
    transport = _Transport(responses + [_resp(content="done")])
    monkeypatch.setattr(agent_loop, "_post_chat", transport)
    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="", context_prompt="x",
        workspace=ws, user=user, store=object(),
    )
    return transport, out


def _all_results(transport):
    """Every tool result in the final payload, in order."""
    return _tool_results(transport, len(transport.payloads) - 1)


def test_tools_note_and_schema_name_the_real_tool_set():
    """Honesty lockstep (handoff §4.4): the scope note names exactly the tools
    the schema offers — no more, no fewer."""
    names = [t["function"]["name"] for t in agent_loop.TOOLS_SCHEMA]
    assert names == ["bash", "read_file", "edit_file", "write_file", "grep", "glob"]
    assert "exactly six tools" in agent_loop.TOOLS_NOTE
    for n in names:
        assert n in agent_loop.TOOLS_NOTE, n
    assert set(agent_loop._GUARD_TOOL_NAME) == set(names)


def test_edit_file_happy_path(armed, monkeypatch):
    ws = armed
    (ws / "app.py").write_text("a = 1\nb = 2\nc = 3\n")
    transport, out = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("r", "read_file", {"path": "app.py"})]),
        _resp(tool_calls=[_call("e", "edit_file", {
            "path": "app.py", "old_string": "b = 2", "new_string": "b = 20"})]),
    ])
    # The fix differs from the original by exactly the fix.
    assert (ws / "app.py").read_text() == "a = 1\nb = 20\nc = 3\n"
    res = _all_results(transport)
    assert res[1].startswith("edited ") and "line 2" in res[1]
    assert out.final_text == "done"


def test_edit_file_refused_without_a_prior_read(armed, monkeypatch):
    ws = armed
    (ws / "app.py").write_text("a = 1\n")
    transport, _ = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("e", "edit_file", {
            "path": "app.py", "old_string": "a = 1", "new_string": "a = 2"})]),
    ])
    assert (ws / "app.py").read_text() == "a = 1\n"
    res = _all_results(transport)[0]
    assert "refused" in res and "read_file" in res  # actionable


def test_edit_file_refused_when_file_changed_since_read(armed, monkeypatch):
    """A read is a snapshot: a bash write after it invalidates it."""
    ws = armed
    (ws / "app.py").write_text("a = 1\n")
    transport, _ = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("r", "read_file", {"path": "app.py"})]),
        _resp(tool_calls=[_call("b", "bash", {
            "command": "sleep 0.01; printf 'a = 1\\nz = 9\\n' > app.py"})]),
        _resp(tool_calls=[_call("e", "edit_file", {
            "path": "app.py", "old_string": "a = 1", "new_string": "a = 2"})]),
    ])
    assert (ws / "app.py").read_text() == "a = 1\nz = 9\n"
    assert "changed after you read it" in _all_results(transport)[2]


def test_edit_file_refuses_ambiguous_old_string(armed, monkeypatch):
    ws = armed
    (ws / "app.py").write_text("x = 0\ny = 1\nx = 0\n")
    transport, _ = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("r", "read_file", {"path": "app.py"})]),
        _resp(tool_calls=[_call("e", "edit_file", {
            "path": "app.py", "old_string": "x = 0", "new_string": "x = 5"})]),
        _resp(tool_calls=[_call("e2", "edit_file", {
            "path": "app.py", "old_string": "x = 0", "new_string": "x = 5",
            "replace_all": True})]),
    ])
    res = _all_results(transport)
    assert "matches 2 places" in res[1] and "lines 1, 3" in res[1]
    assert "replace_all" in res[1]  # tells the model how to proceed
    # The adapted retry works.
    assert (ws / "app.py").read_text() == "x = 5\ny = 1\nx = 5\n"
    assert "replaced 2 occurrences" in res[2]


def test_edit_file_refuses_missing_old_string_and_missing_file(armed, monkeypatch):
    ws = armed
    (ws / "app.py").write_text("    indented = True\n")
    transport, _ = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("r", "read_file", {"path": "app.py"})]),
        _resp(tool_calls=[_call("e", "edit_file", {
            "path": "app.py", "old_string": "indented = False",
            "new_string": "indented = None"})]),
        _resp(tool_calls=[_call("e2", "edit_file", {
            "path": "nope.py", "old_string": "a", "new_string": "b"})]),
    ])
    res = _all_results(transport)
    assert "was not found" in res[1] and "verbatim" in res[1]
    assert (ws / "app.py").read_text() == "    indented = True\n"
    assert "does not exist" in res[2] and "write_file" in res[2]
    assert not (ws / "nope.py").exists()


def test_edit_file_preserves_crlf(armed, monkeypatch):
    ws = armed
    (ws / "w.txt").write_bytes(b"one\r\ntwo\r\n")
    _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("r", "read_file", {"path": "w.txt"})]),
        _resp(tool_calls=[_call("e", "edit_file", {
            "path": "w.txt", "old_string": "two", "new_string": "TWO"})]),
    ])
    assert (ws / "w.txt").read_bytes() == b"one\r\nTWO\r\n"


def test_write_file_refuses_overwrite_without_read(armed, monkeypatch):
    ws = armed
    (ws / "keep.txt").write_text("2000 precious lines\n")
    transport, _ = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("w", "write_file", {
            "path": "keep.txt", "content": "from memory"})]),
        _resp(tool_calls=[_call("r", "read_file", {"path": "keep.txt"})]),
        _resp(tool_calls=[_call("w2", "write_file", {
            "path": "keep.txt", "content": "rewritten after reading"})]),
    ])
    res = _all_results(transport)
    assert "refused" in res[0] and "read_file" in res[0]
    assert res[2].startswith("wrote ")
    assert (ws / "keep.txt").read_text() == "rewritten after reading"


def test_write_file_creates_new_file_without_read_then_may_edit_it(armed, monkeypatch):
    """Creating needs no read, and the model knows what it just wrote."""
    ws = armed
    transport, _ = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("w", "write_file", {
            "path": "sub/new.txt", "content": "hello world\n"})]),
        _resp(tool_calls=[_call("e", "edit_file", {
            "path": "sub/new.txt", "old_string": "world", "new_string": "neo"})]),
    ])
    res = _all_results(transport)
    assert res[0].startswith("wrote ")
    assert res[1].startswith("edited ")
    assert (ws / "sub" / "new.txt").read_text() == "hello neo\n"


def test_run_tool_without_loop_state_refuses_mutation(tmp_path):
    """No state = nothing read: the safe default for any direct caller."""
    (tmp_path / "f.txt").write_text("x\n")
    out = agent_loop._run_tool("edit_file", {"path": "f.txt", "old_string": "x",
                                             "new_string": "y"},
                               workspace=tmp_path, env={})
    assert "refused" in out
    out = agent_loop._run_tool("write_file", {"path": "f.txt", "content": "y"},
                               workspace=tmp_path, env={})
    assert "refused" in out
    assert (tmp_path / "f.txt").read_text() == "x\n"


def test_read_file_pages_by_line(armed, monkeypatch):
    ws = armed
    (ws / "big.txt").write_text("".join(f"line {i}\n" for i in range(1, 5001)))
    transport, _ = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("r1", "read_file", {"path": "big.txt"})]),
        _resp(tool_calls=[_call("r2", "read_file", {
            "path": "big.txt", "offset": 2001, "limit": 10})]),
        _resp(tool_calls=[_call("r3", "read_file", {
            "path": "big.txt", "offset": 4999})]),
        _resp(tool_calls=[_call("r4", "read_file", {
            "path": "big.txt", "offset": 9999})]),
    ])
    r1, r2, r3, r4 = _all_results(transport)
    # Default page: the first 2000 lines, and it SAYS it's partial + how to go on.
    assert r1.startswith("line 1\n") and "line 2000\n" in r1 and "line 2001\n" not in r1
    assert "partial: showing lines 1-2000 of 5000" in r1
    assert "offset=2001" in r1
    # Requested range exactly.
    body2 = r2.split("…[")[0]
    assert body2 == "".join(f"line {i}\n" for i in range(2001, 2011))
    assert "offset=2011" in r2
    # Tail page reports end of file, no continuation offer.
    assert r3.startswith("line 4999\nline 5000\n") and "end of file" in r3
    assert "offset=" not in r3
    # Past the end: actionable error.
    assert "past the end" in r4 and "5000 lines" in r4


def test_read_file_truncation_is_announced_never_silent(armed, monkeypatch):
    """The char budget ends a page at a line boundary and says so; a huge
    single line is clipped and says so. No silent loss."""
    ws = armed
    (ws / "wide.txt").write_text("".join(("%05d" % i) + "x" * 994 + "\n"
                                         for i in range(200)))  # 200KB
    (ws / "oneline.txt").write_text("y" * 10_000 + "\nshort\n")
    transport, _ = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("r1", "read_file", {"path": "wide.txt"})]),
        _resp(tool_calls=[_call("r2", "read_file", {"path": "oneline.txt"})]),
    ])
    r1, r2 = _all_results(transport)
    assert len(r1) <= agent_loop._READ_PAGE_CHARS + 500
    assert "partial: showing lines 1-50 of 200" in r1 and "offset=51" in r1
    body = r1.split("…[partial")[0]
    assert all(len(ln) == 999 for ln in body.splitlines())  # whole lines only
    assert "clipped" in r2 and "short" in r2
    assert len(r2) < 3000


def test_small_file_reads_back_verbatim(armed, monkeypatch):
    ws = armed
    (ws / "s.txt").write_text("exact\ncontent")
    transport, _ = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("r", "read_file", {"path": "s.txt"})]),
    ])
    assert _all_results(transport)[0] == "exact\ncontent"


def test_read_file_deny_prefix_still_blocked_with_paging(armed, monkeypatch):
    ws = armed
    transport, _ = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("r", "read_file", {
            "path": f"{ROOT_CLAUDE}/.credentials.json", "offset": 1, "limit": 5})]),
    ])
    assert "refused on every surface" in _all_results(transport)[0]


# grep / glob ----------------------------------------------------------------

def _tree(ws):
    (ws / "src").mkdir()
    (ws / "src" / "a.py").write_text("import os\ndef alpha():\n    return 1\n")
    (ws / "src" / "b.py").write_text("def beta():\n    return ALPHA\n")
    (ws / "notes.md").write_text("alpha notes\n")
    (ws / ".git").mkdir()
    (ws / ".git" / "HEAD").write_text("alpha in git\n")
    (ws / "bin.dat").write_bytes(b"alpha\0\0binary")


def test_grep_results_shape(armed, monkeypatch):
    ws = armed
    _tree(ws)
    transport, _ = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("g1", "grep", {"pattern": "alpha"})]),
        _resp(tool_calls=[_call("g2", "grep", {"pattern": "alpha",
                                               "ignore_case": True,
                                               "glob": "*.py"})]),
        _resp(tool_calls=[_call("g3", "grep", {"pattern": "alpha",
                                               "ignore_case": True,
                                               "files_only": True})]),
        _resp(tool_calls=[_call("g4", "grep", {"pattern": "def beta",
                                               "context": 1})]),
        _resp(tool_calls=[_call("g5", "grep", {"pattern": "zzz_nothing"})]),
        _resp(tool_calls=[_call("g6", "grep", {"pattern": "(unclosed"})]),
    ])
    g1, g2, g3, g4, g5, g6 = _all_results(transport)
    # Sorted, workspace-relative, path:line: text; .git and binaries skipped.
    assert g1 == "notes.md:1: alpha notes\nsrc/a.py:2: def alpha():"
    assert g2 == "src/a.py:2: def alpha():\nsrc/b.py:2:     return ALPHA"
    assert g3 == "notes.md\nsrc/a.py\nsrc/b.py"
    assert g4 == "src/b.py:1: def beta():\nsrc/b.py-2-     return ALPHA"
    assert g5.startswith("no matches")
    assert g6.startswith("error: invalid regex")


def test_grep_is_deterministic_and_capped(armed, monkeypatch):
    ws = armed
    for i in range(30):
        (ws / f"f{i:02d}.txt").write_text("hit\n" * 20)
    transport, _ = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("g1", "grep", {"pattern": "hit"})]),
        _resp(tool_calls=[_call("g2", "grep", {"pattern": "hit"})]),
        _resp(tool_calls=[_call("g3", "grep", {"pattern": "hit",
                                               "max_results": 100000})]),
    ])
    g1, g2, g3 = _all_results(transport)
    assert g1 == g2
    assert len([ln for ln in g1.splitlines() if ":" in ln and not ln.startswith("…")]) == 100
    assert "capped at 100 matches" in g1
    # The model cannot raise the cap past the hard max.
    assert len([ln for ln in g3.splitlines() if not ln.startswith("…")]) == agent_loop._GREP_MAX_RESULTS
    assert len(g3) <= agent_loop._SEARCH_OUTPUT_CAP + 300


def test_glob_results_shape_and_caps(armed, monkeypatch):
    ws = armed
    _tree(ws)
    for i in range(12):
        (ws / "src" / f"m{i:02d}.py").write_text("")
    transport, _ = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("g1", "glob", {"pattern": "**/*.py"})]),
        _resp(tool_calls=[_call("g2", "glob", {"pattern": "*.py"})]),
        _resp(tool_calls=[_call("g3", "glob", {"pattern": "**/*.{md,dat}"})]),
        _resp(tool_calls=[_call("g4", "glob", {"pattern": "**/*.py",
                                               "max_results": 5})]),
        _resp(tool_calls=[_call("g5", "glob", {"pattern": "*.py",
                                               "path": "src"})]),
    ])
    g1, g2, g3, g4, g5 = _all_results(transport)
    lines = g1.splitlines()
    assert lines == sorted(lines) and len(lines) == 14
    assert lines[0] == "src/a.py"
    assert g2.startswith("no files match") and "'**/*.py'" in g2  # recursion hint
    assert g3 == "bin.dat\nnotes.md"
    assert len([ln for ln in g4.splitlines() if not ln.startswith("…")]) == 5
    assert "capped at 5 paths" in g4
    assert g5.splitlines()[0] == "src/a.py" and len(g5.splitlines()) == 14


def test_grep_and_glob_honor_deny_prefixes(armed, monkeypatch):
    """The credential stores are pruned from every walk and refused as a root
    — on an OPEN (super admin) turn, exactly like read_file."""
    ws = armed
    _tree(ws)
    secret = ws / "vault"
    secret.mkdir()
    (secret / "tokens.json").write_text('{"alpha": "sk-live-SECRET"}\n')
    monkeypatch.setattr(agent_loop, "_DENY_READ_PREFIXES",
                        agent_loop._DENY_READ_PREFIXES + (str(secret.resolve()),))
    transport, _ = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("g1", "grep", {"pattern": "alpha"})]),
        _resp(tool_calls=[_call("g2", "glob", {"pattern": "**/*.json"})]),
        _resp(tool_calls=[_call("g3", "grep", {"pattern": "alpha", "path": "vault"})]),
        _resp(tool_calls=[_call("g4", "glob", {"pattern": "*", "path": "vault"})]),
        _resp(tool_calls=[_call("g5", "glob", {"pattern": str(secret) + "/*.json"})]),
        _resp(tool_calls=[_call("g6", "grep", {"pattern": "x",
                                               "path": ROOT_CLAUDE})]),
    ])
    g1, g2, g3, g4, g5, g6 = _all_results(transport)
    assert "SECRET" not in g1 and "vault" not in g1
    assert "tokens.json" not in g2
    for r in (g3, g4, g5, g6):
        assert "refused on every surface" in r, r


def test_grep_and_glob_skip_symlinks_into_deny_prefixes(armed, monkeypatch):
    ws = armed
    secret = ws.parent / (ws.name + "-secret")
    secret.mkdir()
    (secret / "k.txt").write_text("alpha-key\n")
    (ws / "link.txt").symlink_to(secret / "k.txt")
    monkeypatch.setattr(agent_loop, "_DENY_READ_PREFIXES",
                        agent_loop._DENY_READ_PREFIXES + (str(secret.resolve()),))
    transport, _ = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("g1", "grep", {"pattern": "alpha"})]),
        _resp(tool_calls=[_call("g2", "glob", {"pattern": "*.txt"})]),
    ])
    g1, g2 = _all_results(transport)
    assert "alpha-key" not in g1
    assert "link.txt" not in g2


class _GuardSpy:
    """Records every guard_rules.evaluate call; denies what ``deny`` says."""

    def __init__(self, deny=lambda tool, tin: None):
        self.calls = []
        self.deny = deny

    def __call__(self, tool, tin, workspace):
        self.calls.append((tool, dict(tin)))
        return self.deny(tool, tin)


@pytest.mark.parametrize("name,args", [
    ("grep", {"pattern": "alpha", "path": "src"}),
    ("glob", {"pattern": "**/*.py", "path": "src"}),
    ("edit_file", {"path": "src/a.py", "old_string": "a", "new_string": "b"}),
])
def test_guarded_new_tools_route_through_guard_gate(armed_guarded, monkeypatch,
                                                    name, args):
    """GUARDED turns: grep/glob/edit_file each hit guard_rules.evaluate BEFORE
    running, judged on their resolved target, and a denial is the result."""
    ws = armed_guarded
    _tree(ws)
    import neo.core.guard_rules as gr
    spy = _GuardSpy(deny=lambda tool, tin: "test denial")
    monkeypatch.setattr(gr, "evaluate", spy)
    before = (ws / "src" / "a.py").read_text()
    transport, _ = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("c", name, args)]),
    ], user="gray@example.com")
    res = _all_results(transport)[0]
    assert res.startswith("Blocked:") and "test denial" in res
    want_tool = "Edit" if name == "edit_file" else "Read"
    assert spy.calls[0][0] == want_tool
    assert spy.calls[0][1]["file_path"].startswith(str(ws / "src"))
    assert (ws / "src" / "a.py").read_text() == before
    assert "alpha" not in res


def test_guarded_search_withholds_files_the_guard_would_deny(armed_guarded,
                                                             monkeypatch):
    """A broad root passes the guard, but each visited file is judged as a
    Read of that file — a search can't surface what read_file would deny."""
    ws = armed_guarded
    _tree(ws)
    import neo.core.guard_rules as gr
    spy = _GuardSpy(deny=lambda tool, tin: (
        "secret" if tin.get("file_path", "").endswith("notes.md") else None))
    monkeypatch.setattr(gr, "evaluate", spy)
    transport, _ = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("g1", "grep", {"pattern": "alpha"})]),
        _resp(tool_calls=[_call("g2", "glob", {"pattern": "**/*.md"})]),
    ], user="gray@example.com")
    g1, g2 = _all_results(transport)
    assert "notes.md" not in g1.split("…[")[0] and "src/a.py:2" in g1
    assert "withheld by the guard" in g1
    assert "notes.md" not in g2.split("…[")[0]


def test_guarded_search_per_file_check_fails_closed(armed_guarded, monkeypatch):
    ws = armed_guarded
    _tree(ws)
    import neo.core.guard_rules as gr
    calls = {"n": 0}

    def flaky(tool, tin, workspace):
        calls["n"] += 1
        if calls["n"] == 1:
            return None  # the root passes
        raise RuntimeError("rules unreadable")

    monkeypatch.setattr(gr, "evaluate", flaky)
    transport, _ = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("g", "grep", {"pattern": "alpha"})]),
    ], user="gray@example.com")
    res = _all_results(transport)[0]
    assert "alpha notes" not in res and "def alpha" not in res
    assert "withheld by the guard" in res


def test_guarded_real_rules_allow_workspace_search(armed_guarded, monkeypatch):
    """With the REAL rules, a guarded member's search of their own workspace
    works (parity's other half: ordinary work passes)."""
    ws = armed_guarded
    _tree(ws)
    transport, _ = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("g", "grep", {"pattern": "def alpha"})]),
        _resp(tool_calls=[_call("r", "read_file", {"path": "src/a.py"})]),
        _resp(tool_calls=[_call("e", "edit_file", {
            "path": "src/a.py", "old_string": "return 1", "new_string": "return 2"})]),
    ], user="gray@example.com")
    g, r, e = _all_results(transport)
    assert g == "src/a.py:2: def alpha():"
    assert e.startswith("edited ")


def test_guarded_real_rules_block_edit_of_echo_repo(armed_guarded, monkeypatch):
    ws = armed_guarded
    target = f"{guard_rules.ECHO_REPO}/neo/core/agent_loop.py"
    transport, _ = _turn(ws, monkeypatch, [
        _resp(tool_calls=[_call("e", "edit_file", {
            "path": target, "old_string": "a", "new_string": "b"})]),
    ], user="gray@example.com")
    assert _all_results(transport)[0].startswith("Blocked:")
