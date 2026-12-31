"""Neo loop P2 — an external (agent_loop) turn survives a restart.

Before: restart-never-loses-a-turn covered the Claude/SDK path only. An
external-model turn ran in a neo_worker whose message list lived in memory,
and session_worker cleared its inflight_turns row before spawning it — so a
restart mid-loop lost every step, and the reaper's re-run started over from
the bare prompt (re-doing, or double-doing, the work).

Contracts pinned here:
1. CHECKPOINT after every model response and every tool result, under the
   turn's inflight row (key = ask + requester), never containing the system
   prompt.
2. RESUME: a re-run of the same ask continues from the checkpoint — the model
   is called with the checkpointed history, not the bare prompt — and steps /
   elapsed time carry over (no budget raise).
3. HONESTY: a tool call in flight at kill time is never replayed; it gets the
   INTERRUPTED_RESULT.
4. CLEANUP on success, on error-out, and when stale; a changed ask (steer) or
   another requester ignores the checkpoint.
5. KILL SWITCH ECHO_NEO_CHECKPOINT=0: no file, no row kept.
6. session_worker keeps the row for external-model turns only, and does not
   stack a second worker on a resume.
7. THE MID-LOOP RESTART: a subprocess SIGKILLed after step 2 of a scripted
   4-step turn, re-dispatched through resume_inflight, completes with steps
   3-4 only.

Mutation checks (run by hand, recorded in the commit): make _load_checkpoint
return None → test 7 and the resume units fail; drop _close_interrupted_calls
→ the interrupted test fails; make _keeps_inflight return False → test 7 fails
(the row is gone, nothing resumes).
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import agent_loop  # noqa: E402
from neo.core.storage import Store  # noqa: E402
import neo.web.session_worker as sw  # noqa: E402
import neo.web.neo_session as es  # noqa: E402

REQ = "alex@example.com"
ASK = "do the four things"


# --- helpers -----------------------------------------------------------------

def _resp(content=None, tool_calls=None):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return {"choices": [{"message": msg}]}


def _bash(call_id, cmd):
    return {"id": call_id, "type": "function",
            "function": {"name": "bash", "arguments": json.dumps({"command": cmd})}}


class _Killed(BaseException):
    """Stands in for the process dying: a BaseException, so the loop's
    error-out cleanup (``except Exception``) does not run — like SIGKILL."""


class _Transport:
    def __init__(self, responses, on_call=None):
        self.responses = list(responses)
        self.payloads = []
        self.on_call = on_call

    def __call__(self, spec, key, payload, timeout_sec):
        self.payloads.append(json.loads(json.dumps(payload)))  # snapshot
        if self.on_call:
            self.on_call(len(self.payloads))
        if not self.responses:
            raise AssertionError("transport exhausted")
        r = self.responses.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r


class _InflightStore:
    """The two inflight reads/writes the loop performs, in memory."""

    def __init__(self, prompt=ASK, requester=REQ, tn=7):
        self.rows = {tn: {"task_number": tn, "prompt": prompt,
                          "requester": requester, "started_at": int(time.time()),
                          "attempts": 0}}

    def get_turn_inflight(self, tn):
        return self.rows.get(int(tn))

    def clear_turn_inflight(self, tn):
        self.rows.pop(int(tn), None)


@pytest.fixture
def armed(monkeypatch, tmp_path):
    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "1")
    monkeypatch.delenv("ECHO_NEO_CHECKPOINT", raising=False)
    monkeypatch.setattr(agent_loop, "tool_policy", lambda u, s: agent_loop.OPEN)
    monkeypatch.setattr(agent_loop, "_turn_env", lambda u, s, t, w=None: dict(os.environ))
    from neo.core import providers
    monkeypatch.setattr(providers, "_api_key", lambda p, u=None: "sk-test")
    return tmp_path


def _turn(ws, store, context="CTX", user=REQ):
    return agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="SYS-SECRET-PROMPT", context_prompt=context,
        workspace=ws, timeout_sec=600, user=user, store=store, task_number=7,
    )


def _ckpt_files(ws):
    d = Path(ws) / agent_loop._CHECKPOINT_DIR
    return sorted(p for p in d.glob("*.json")) if d.is_dir() else []


def _ckpt(ws):
    files = _ckpt_files(ws)
    assert len(files) == 1, files
    return json.loads(files[0].read_text())


def _kill_after_two_steps(ws, monkeypatch, store):
    """Run a turn whose 3rd model call 'kills the process'. Leaves the
    checkpoint of a turn that completed steps 1-2 (tool results folded in)."""
    t = _Transport([
        _resp(tool_calls=[_bash("c1", "echo one >> fx.txt")]),
        _resp("halfway", tool_calls=[_bash("c2", "echo two >> fx.txt")]),
        _Killed(),
    ])
    monkeypatch.setattr(agent_loop, "_post_chat", t)
    with pytest.raises(_Killed):
        _turn(ws, store)
    return t


# --- 1. checkpoint per step ---------------------------------------------------

def test_checkpoint_is_written_after_every_step(armed, monkeypatch):
    store = _InflightStore()
    seen = []

    def on_call(n):  # what is on disk when the model is asked for step n
        seen.append(_ckpt(armed) if _ckpt_files(armed) else None)

    t = _Transport([
        _resp(tool_calls=[_bash("c1", "echo one")]),
        _resp(tool_calls=[_bash("c2", "echo two")]),
        _resp("done"),
    ], on_call=on_call)
    monkeypatch.setattr(agent_loop, "_post_chat", t)
    out = _turn(armed, store)
    assert out.final_text == "done"
    assert seen[0] is None                       # nothing before step 1
    assert seen[1]["steps"] == 1 and seen[2]["steps"] == 2
    tools = [m for m in seen[2]["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tools] == ["c1", "c2"]
    assert "one" in tools[0]["content"] and "two" in tools[1]["content"]
    # never the system prompt; the original ask IS kept
    blob = json.dumps(seen[2])
    assert "SYS-SECRET-PROMPT" not in blob and seen[2]["messages"][0] == {
        "role": "user", "content": "CTX"}
    assert seen[2]["key"] == agent_loop.checkpoint_key(ASK, REQ)


# --- 2. resume ----------------------------------------------------------------

def test_resume_continues_from_the_checkpoint_not_the_bare_prompt(armed, monkeypatch):
    store = _InflightStore()
    _kill_after_two_steps(armed, monkeypatch, store)
    assert _ckpt(armed)["steps"] == 2
    assert store.rows, "a killed turn keeps its in-flight row"

    t2 = _Transport([_resp(tool_calls=[_bash("c3", "echo three >> fx.txt")]),
                     _resp("finished")])
    monkeypatch.setattr(agent_loop, "_post_chat", t2)
    out = _turn(armed, store, context="[resumed after a restart] different CTX")
    first = t2.payloads[0]["messages"]
    assert first[0]["role"] == "system" and "SYS-SECRET-PROMPT" in first[0]["content"]
    assert first[1] == {"role": "user", "content": "CTX"}   # checkpointed ask
    assert [m["tool_call_id"] for m in first if m["role"] == "tool"] == ["c1", "c2"]
    assert len(first) == 6  # sys, user, (asst, tool) x2 — NOT the bare prompt
    # steps 1-2 were not re-run
    assert (armed / "fx.txt").read_text().split() == ["one", "two", "three"]
    # text produced before the kill is still in the delivered answer
    assert "halfway" in out.final_text and "finished" in out.final_text
    assert _ckpt_files(armed) == [] and store.rows == {}


def test_resume_carries_the_step_budget_no_raise(armed, monkeypatch):
    monkeypatch.setenv("ECHO_EXTERNAL_MAX_STEPS", "4")
    store = _InflightStore()
    _kill_after_two_steps(armed, monkeypatch, store)
    runaway = _Transport([_resp(tool_calls=[_bash(f"r{i}", "true")]) for i in range(10)])
    monkeypatch.setattr(agent_loop, "_post_chat", runaway)
    out = _turn(armed, store)
    assert len(runaway.payloads) == 2          # steps 3 and 4 only
    assert "NEO_EXTERNAL_MAX_STEPS=4 step cap reached" in out.final_text


def test_resume_carries_elapsed_time(armed, monkeypatch):
    store = _InflightStore()
    _kill_after_two_steps(armed, monkeypatch, store)
    path = _ckpt_files(armed)[0]
    data = json.loads(path.read_text())
    data["elapsed"] = 595.0                    # of a 600s budget
    path.write_text(json.dumps(data))
    t = _Transport([_resp("should not be asked")])
    monkeypatch.setattr(agent_loop, "_post_chat", t)
    out = _turn(armed, store)
    assert t.payloads == [] and "time budget exhausted" in out.final_text


def test_resume_wrapped_row_prompt_still_matches(armed, monkeypatch):
    """resume_inflight re-marks the row with the session worker's resume
    wrapper, which mark_turn_inflight APPENDS — the ask is unchanged."""
    store = _InflightStore()
    _kill_after_two_steps(armed, monkeypatch, store)
    w = sw.SessionWorker.__new__(sw.SessionWorker)
    wrapped = w._resume_prompt({"prompt": ASK})
    store.rows[7]["prompt"] = ASK + "\n\n" + wrapped
    t = _Transport([_resp("ok")])
    monkeypatch.setattr(agent_loop, "_post_chat", t)
    _turn(armed, store)
    assert len(t.payloads[0]["messages"]) == 6


def test_turn_ask_unwraps_the_real_resume_prompt():
    assert agent_loop._RESUME_PREFIX == sw.RESUME_PREFIX
    w = sw.SessionWorker.__new__(sw.SessionWorker)
    once = w._resume_prompt({"prompt": ASK})
    twice = w._resume_prompt({"prompt": ASK + "\n\n" + once})
    for p in (ASK, once, ASK + "\n\n" + once, ASK + "\n\n" + once + "\n\n" + twice):
        assert agent_loop.turn_ask(p) == ASK
    assert agent_loop.turn_ask(ASK + "\n\nand also slide 9") != ASK


# --- 3. the interrupted tool call --------------------------------------------

def test_a_call_in_flight_at_kill_time_is_reported_not_replayed(armed, monkeypatch):
    store = _InflightStore()
    ran = []
    real = agent_loop._run_tool

    def tool(name, args, **kw):
        ran.append(args.get("command"))
        if args.get("command") == "slow-two":
            raise _Killed()                    # dies while the call runs
        return real(name, args, **kw)

    monkeypatch.setattr(agent_loop, "_run_tool", tool)
    t1 = _Transport([_resp(tool_calls=[_bash("c1", "echo one"),
                                       _bash("c2", "slow-two")])])
    monkeypatch.setattr(agent_loop, "_post_chat", t1)
    with pytest.raises(_Killed):
        _turn(armed, store)

    t2 = _Transport([_resp("checked")])
    monkeypatch.setattr(agent_loop, "_post_chat", t2)
    _turn(armed, store)
    msgs = t2.payloads[0]["messages"]
    tools = [m for m in msgs if m["role"] == "tool"]
    assert tools[0]["tool_call_id"] == "c1" and "one" in tools[0]["content"]
    assert tools[1] == {"role": "tool", "tool_call_id": "c2",
                        "content": agent_loop.INTERRUPTED_RESULT}
    assert ran == ["echo one", "slow-two"]     # nothing replayed
    assert "UNKNOWN" in agent_loop.INTERRUPTED_RESULT


def test_close_interrupted_calls_without_ids_is_positional():
    msgs = [{"role": "user", "content": "x"},
            {"role": "assistant", "content": None,
             "tool_calls": [{"function": {"name": "bash"}}, {"function": {"name": "bash"}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": "ok"}]
    assert agent_loop._close_interrupted_calls(msgs) == 1
    assert msgs[-1]["content"] == agent_loop.INTERRUPTED_RESULT
    assert agent_loop._close_interrupted_calls(msgs) == 0


# --- 4. cleanup + mismatch ----------------------------------------------------

def test_success_removes_checkpoint_and_row(armed, monkeypatch):
    store = _InflightStore()
    monkeypatch.setattr(agent_loop, "_post_chat", _Transport([
        _resp(tool_calls=[_bash("c1", "true")]), _resp("done")]))
    _turn(armed, store)
    assert _ckpt_files(armed) == [] and store.rows == {}


def test_provider_error_removes_checkpoint_and_row(armed, monkeypatch):
    store = _InflightStore()
    monkeypatch.setattr(agent_loop, "_post_chat", _Transport([
        _resp(tool_calls=[_bash("c1", "true")]), RuntimeError("upstream 500")]))
    out = _turn(armed, store)
    assert out.error and _ckpt_files(armed) == [] and store.rows == {}


def test_exception_out_of_the_loop_removes_checkpoint_and_row(armed, monkeypatch):
    store = _InflightStore()
    monkeypatch.setattr(agent_loop, "_post_chat", _Transport([
        _resp(tool_calls=[_bash("c1", "true"), _bash("c2", "true")])]))
    calls = []

    def tool(name, args, **kw):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("tool bug")
        return "ok"

    monkeypatch.setattr(agent_loop, "_run_tool", tool)
    with pytest.raises(RuntimeError):
        _turn(armed, store)
    assert _ckpt_files(armed) == [] and store.rows == {}


def test_a_changed_ask_ignores_the_checkpoint_and_keeps_the_row(armed, monkeypatch):
    store = _InflightStore()
    _kill_after_two_steps(armed, monkeypatch, store)
    store.rows[7]["prompt"] = ASK + "\n\nactually, also do slide 9"   # a steer
    t = _Transport([_resp("fresh")])
    monkeypatch.setattr(agent_loop, "_post_chat", t)
    _turn(armed, store, context="NEW CTX")
    assert [m["role"] for m in t.payloads[0]["messages"]] == ["system", "user"]
    assert t.payloads[0]["messages"][1]["content"] == "NEW CTX"
    # this run's key matched the new row, so it cleared it; the old
    # checkpoint (other key) is left for the stale sweep
    assert store.rows == {}
    assert len(_ckpt_files(armed)) == 1


def test_another_requester_ignores_the_checkpoint(armed, monkeypatch):
    store = _InflightStore()
    _kill_after_two_steps(armed, monkeypatch, store)
    t = _Transport([_resp("fresh")])
    monkeypatch.setattr(agent_loop, "_post_chat", t)
    _turn(armed, store, user="mallory@example.com")
    assert len(t.payloads[0]["messages"]) == 2


def test_row_cleared_only_if_it_is_still_this_turns(armed, monkeypatch):
    store = _InflightStore()

    def steer(n):  # a follow-up lands mid-turn and is appended to the row
        if n == 2:
            store.rows[7]["prompt"] = ASK + "\n\nand slide 9"

    monkeypatch.setattr(agent_loop, "_post_chat", _Transport([
        _resp(tool_calls=[_bash("c1", "true")]), _resp("done")], on_call=steer))
    _turn(armed, store)
    assert 7 in store.rows, "the steer's row belongs to the turn answering it"


def test_stale_checkpoint_is_ignored_and_swept(armed, monkeypatch):
    store = _InflightStore()
    _kill_after_two_steps(armed, monkeypatch, store)
    path = _ckpt_files(armed)[0]
    old = time.time() - 7 * 3600
    data = json.loads(path.read_text()); data["saved_at"] = old
    path.write_text(json.dumps(data)); os.utime(path, (old, old))
    t = _Transport([_resp("fresh")])
    monkeypatch.setattr(agent_loop, "_post_chat", t)
    _turn(armed, store)
    assert len(t.payloads[0]["messages"]) == 2
    assert _ckpt_files(armed) == []


def test_torn_checkpoint_starts_fresh(armed, monkeypatch):
    store = _InflightStore()
    key = agent_loop.checkpoint_key(ASK, REQ)
    p = agent_loop._checkpoint_path(armed, key)
    p.parent.mkdir(parents=True); p.write_text('{"v": 1, "key": "' + key[:10])
    t = _Transport([_resp("fresh")])
    monkeypatch.setattr(agent_loop, "_post_chat", t)
    assert _turn(armed, store).final_text == "fresh"


def test_no_inflight_row_means_no_checkpoint(armed, monkeypatch):
    """Store-less callers (Slack, tests, the reaper with no row) are
    untouched: nothing is written."""
    monkeypatch.setattr(agent_loop, "_post_chat", _Transport([
        _resp(tool_calls=[_bash("c1", "true")]), _Killed()]))
    with pytest.raises(_Killed):
        _turn(armed, None)
    assert _ckpt_files(armed) == []


def test_toolless_path_clears_its_row(monkeypatch, tmp_path):
    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "0")
    from neo.core import providers
    from neo.core.runner import RunResult
    monkeypatch.setattr(providers, "run_external", lambda **kw: RunResult())
    store = _InflightStore()
    _turn(tmp_path, store)
    assert store.rows == {}


# --- 5. kill switch -----------------------------------------------------------

def test_kill_switch_writes_nothing_and_leaves_the_row(armed, monkeypatch):
    monkeypatch.setenv("ECHO_NEO_CHECKPOINT", "0")
    store = _InflightStore()
    _kill_after_two_steps(armed, monkeypatch, store)
    assert _ckpt_files(armed) == []
    monkeypatch.setattr(agent_loop, "_post_chat", _Transport([_resp("done")]))
    _turn(armed, store)
    assert 7 in store.rows  # the loop does not own rows with the switch off


# --- 6. session_worker wiring -------------------------------------------------

def _real_store():
    st = Store(Path(tempfile.mktemp(suffix=".db")))
    tn, _ = st.get_or_create_task(
        thread_ts="web-neo", session_uuid="u1", conversation_id=None,
        local_task_id="web-neo", user_message="New conversation", now=1000,
        task_kind="dm_claude",
    )
    return st, tn


class _DecliningManager:
    """neo_session's answer for an external-model task: no Claude session."""

    def __init__(self):
        self.sessions = {}

    async def try_steer(self, task, prompt, *, requester_email=None):
        return False

    async def submit_turn(self, store, task, prompt, system_prompt, **kw):
        raise es.SessionUnavailable("runs on the provider path")


def _worker(st, tmp_path, spawned):
    w = sw.SessionWorker(store=st, manager=_DecliningManager(),
                         sock_path=str(tmp_path / "w.sock"))
    w._build_turn = lambda task, prompt: {
        "system_prompt": "S", "context_prompt": "C", "deliver": lambda *a, **k: None}
    w._requester_of = lambda task: REQ
    w._spawn_legacy = lambda tn, prompt: spawned.append((tn, prompt))
    return w


def test_storage_get_turn_inflight():
    st, tn = _real_store()
    assert st.get_turn_inflight(tn) is None
    st.mark_turn_inflight(tn, ASK, requester=REQ)
    row = st.get_turn_inflight(tn)
    assert row["prompt"] == ASK and row["requester"] == REQ
    from neo.core.storage import ScopedStore
    assert "get_turn_inflight" in ScopedStore.SCOPE_SAFE


def test_external_turn_keeps_its_row_claude_fallback_does_not(monkeypatch, tmp_path):
    # Break-glass world: only there does a Claude task still take the legacy
    # SDK fallback whose row is cleared. Without the env, the Claude Code
    # kill routes it external — covered by the next test.
    monkeypatch.setenv("ECHO_CLAUDE_CODE_FALLBACK", "1")
    monkeypatch.delenv("ECHO_NEO_CHECKPOINT", raising=False)
    st, tn = _real_store()
    spawned = []
    w = _worker(st, tmp_path, spawned)
    st.set_task_model(tn, "gpt-5.4")
    asyncio.run(w._run_turn(st.get_task(tn), ASK))
    assert spawned == [(tn, ASK)] and st.get_turn_inflight(tn)["prompt"] == ASK

    st2, tn2 = _real_store()  # a Claude task whose session is unavailable
    spawned2 = []
    asyncio.run(_worker(st2, tmp_path, spawned2)._run_turn(st2.get_task(tn2), ASK))
    assert spawned2 == [(tn2, ASK)] and st2.get_turn_inflight(tn2) is None


def test_neo_pinned_claude_task_is_external_and_keeps_its_row(monkeypatch, tmp_path):
    """The rollback world: a default (Claude) task runs on the
    legacy harness again, so its inflight row clears like pre-P2; a thread
    OPTED INTO Neo's loop (runtime="neo") runs external and keeps the row
    for resume."""
    monkeypatch.delenv("ECHO_CLAUDE_CODE_FALLBACK", raising=False)
    monkeypatch.delenv("ECHO_NEO_CHECKPOINT", raising=False)
    st, tn = _real_store()  # no model pin: the default, which is Claude
    spawned = []
    asyncio.run(_worker(st, tmp_path, spawned)._run_turn(st.get_task(tn), ASK))
    assert spawned == [(tn, ASK)]
    assert st.get_turn_inflight(tn) is None  # legacy fallback clears it

    st2, tn2 = _real_store()
    st2.set_task_runtime(tn2, "neo")
    spawned2 = []
    asyncio.run(_worker(st2, tmp_path, spawned2)._run_turn(st2.get_task(tn2), ASK))
    assert spawned2 == [(tn2, ASK)]
    assert st2.get_turn_inflight(tn2)["prompt"] == ASK


def test_kill_switch_restores_pre_p2_session_worker(monkeypatch, tmp_path):
    monkeypatch.setenv("ECHO_NEO_CHECKPOINT", "0")
    st, tn = _real_store()
    st.set_task_model(tn, "gpt-5.4")
    spawned = []
    asyncio.run(_worker(st, tmp_path, spawned)._run_turn(st.get_task(tn), ASK))
    assert spawned and st.get_turn_inflight(tn) is None


@pytest.mark.parametrize("ages,spawns", [([], True), ([(123, 5)], False), (None, False)])
def test_resume_does_not_stack_a_second_worker(monkeypatch, tmp_path, ages, spawns):
    monkeypatch.delenv("ECHO_NEO_CHECKPOINT", raising=False)
    from neo.web.routes import tasks as tasks_mod
    monkeypatch.setattr(tasks_mod, "_live_worker_ages", lambda tn: ages)
    st, tn = _real_store()
    st.set_task_model(tn, "gpt-5.4")
    st.mark_turn_inflight(tn, ASK, requester=REQ)
    spawned = []
    w = _worker(st, tmp_path, spawned)

    async def go():
        await w.resume_inflight()
        await asyncio.gather(*list(w._turn_tasks))

    asyncio.run(go())
    assert bool(spawned) is spawns
    assert st.get_turn_inflight(tn) is not None  # row stays for whoever runs it


# --- 7. THE MID-LOOP RESTART (subprocess, SIGKILL) ----------------------------

CHILD = Path(__file__).resolve().parent / "neo_restart_child.py"


def _calls(path):
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


def test_mid_loop_restart_resumes_with_steps_3_and_4_only(monkeypatch, tmp_path):
    monkeypatch.delenv("ECHO_NEO_CHECKPOINT", raising=False)
    monkeypatch.setattr(sw, "_REPO_ROOT", ROOT, raising=False)
    st, tn = _real_store()
    st.set_task_model(tn, "gpt-5.4")
    ws = tmp_path / "ws"; ws.mkdir()
    calls_path = tmp_path / "calls.jsonl"
    env = {k: v for k, v in os.environ.items() if k != "ECHO_NEO_CHECKPOINT"}
    procs = []

    def spawn(run_id, hang_at, prompt):
        p = subprocess.Popen(
            [sys.executable, str(CHILD), str(st.db_path), str(tn), str(ws),
             str(calls_path), run_id, str(hang_at)],
            env={**env, "CHILD_CONTEXT": f"context built from: {prompt[:60]}"},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        procs.append(p)
        return p

    # RUN 1 — the session worker accepts the turn and hands it to a worker,
    # which is SIGKILLed once steps 1-2 are complete (it hangs inside step 3).
    w1 = _worker(st, tmp_path, [])
    w1._spawn_legacy = lambda n, prompt: spawn("run1", 3, prompt)
    asyncio.run(w1._run_turn(st.get_task(tn), ASK))
    p1 = procs[0]
    deadline = time.time() + 60
    while time.time() < deadline and not any(
            c["run"] == "run1" and c["step"] == 3 for c in _calls(calls_path)):
        assert p1.poll() is None, p1.communicate()
        time.sleep(0.05)
    assert any(c["step"] == 3 for c in _calls(calls_path)), "run1 never reached step 3"
    os.kill(p1.pid, signal.SIGKILL)
    p1.wait(timeout=10)
    assert p1.returncode == -signal.SIGKILL
    assert (ws / "side_effects.txt").read_text().split() == ["step1", "step2"]
    assert st.get_turn_inflight(tn) is not None, "the killed turn is still in flight"

    # RESTART — the next worker's resume_inflight re-dispatches the row.
    w2 = _worker(st, tmp_path, [])
    w2._spawn_legacy = lambda n, prompt: spawn("run2", 0, prompt)

    async def resume():
        out = await w2.resume_inflight()
        await asyncio.gather(*list(w2._turn_tasks))
        return out

    assert asyncio.run(resume()) == [tn]
    p2 = procs[1]
    out, err = p2.communicate(timeout=120)
    assert p2.returncode == 0, err[-3000:]
    final = json.loads(out.strip().splitlines()[-1])

    run2 = [c for c in _calls(calls_path) if c["run"] == "run2"]
    assert [c["step"] for c in run2] == [3, 4], run2
    # step 3 was asked WITH steps 1-2's results and the ORIGINAL context —
    # the checkpointed history, not the resume prompt rebuilt from scratch
    assert len(run2[0]["tool_results"]) == 2
    assert run2[0]["user"] == f"context built from: {ASK}"
    assert final == {"final_text": "all four steps done", "error": None}
    # every side effect exactly once — nothing replayed
    assert (ws / "side_effects.txt").read_text().split() == ["step1", "step2", "step3"]
    assert _ckpt_files(ws) == [] and st.get_turn_inflight(tn) is None
    print(f"MID-LOOP RESTART OK: run1 killed after step 2; run2 steps="
          f"{[c['step'] for c in run2]}; final={final['final_text']!r}")
