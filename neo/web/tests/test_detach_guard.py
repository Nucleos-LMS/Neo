"""Detach guard + tools/detach.py: long work survives the turn and reports back.

A long job launched with Bash run_in_background dies when the reply that
started it ends: no result comes back and the thread goes quiet. A skill
forbidding this is not enough when the always-loaded prompt recommends
run_in_background. These tests pin the enforcement (the guard), the corrected
prompt text, and the replacement launcher end to end.

Paths are relative to this file: the gate runs this in a detached worktree.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from neo.core import detach_guard as dg  # noqa: E402

GUARD = ROOT / "neo" / "core" / "detach_guard.py"
DETACH = ROOT / "tools" / "detach.py"


# ------------------------------------------------------------------ guard

def test_background_bash_is_denied_and_names_the_launcher():
    why = dg.evaluate("Bash", {"command": "pytest", "run_in_background": True}, env={})
    assert why and "tools/detach.py launch" in why


def test_foreground_bash_is_allowed():
    assert dg.evaluate("Bash", {"command": "pytest"}, env={}) is None
    assert dg.evaluate("Bash", {"command": "x", "run_in_background": False}, env={}) is None


@pytest.mark.parametrize("tool", ["Agent", "Task"])
def test_subagents_are_denied_unless_explicitly_foreground(tool):
    # The Agent tool defaults to BACKGROUND, so an omitted flag is a denial.
    assert dg.evaluate(tool, {"prompt": "x"}, env={})
    assert dg.evaluate(tool, {"prompt": "x", "run_in_background": True}, env={})
    assert dg.evaluate(tool, {"prompt": "x", "run_in_background": False}, env={}) is None


def test_other_tools_and_kill_switch():
    assert dg.evaluate("Read", {"file_path": "/x"}, env={}) is None
    assert dg.evaluate("Bash", {"run_in_background": True},
                       env={"ECHO_DETACH_GUARD": "0"}) is None


def test_garbage_fails_open():
    assert dg.evaluate("Bash", None, env={}) is None
    assert dg.evaluate("Bash", "nonsense", env={}) is None  # type: ignore[arg-type]


def test_script_form_exit2_denies_and_0_allows(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "ECHO_DETACH_GUARD"}
    deny = subprocess.run([sys.executable, str(GUARD)], input=json.dumps(
        {"tool_name": "Bash", "tool_input": {"command": "x", "run_in_background": True},
         "cwd": str(tmp_path)}), capture_output=True, text=True, env=env)
    assert deny.returncode == 2 and "detach.py" in deny.stderr
    ok = subprocess.run([sys.executable, str(GUARD)], input=json.dumps(
        {"tool_name": "Bash", "tool_input": {"command": "x"}}),
        capture_output=True, text=True, env=env)
    assert ok.returncode == 0


def test_sdk_callback_denies_with_reason(tmp_path):
    cb = dg.hook_callback(tmp_path)
    out = asyncio.run(cb({"tool_name": "Bash",
                          "tool_input": {"command": "x", "run_in_background": True}},
                         None, None))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert asyncio.run(cb({"tool_name": "Bash", "tool_input": {"command": "x"}},
                          None, None)) == {}
    assert (tmp_path / ".claude" / dg.LOG_NAME).exists()


def test_engine_installs_the_guard_on_both_turn_shapes(monkeypatch, tmp_path):
    monkeypatch.delenv("ECHO_DETACH_GUARD", raising=False)
    from neo.core import engine

    for persistent in (False, True):
        opts = engine.build_claude_options(workspace=tmp_path, requester=None, store=None, system_job="triage",
                                           task_number=1, persistent=persistent)
        matchers = [m.matcher for m in (opts.hooks or {}).get("PreToolUse", [])]
        assert "Bash|Agent|Task" in matchers, (persistent, matchers)


def test_prompts_no_longer_recommend_run_in_background():
    """The always-loaded prompt and the wrap-up notice used to TELL the model
    to use run_in_background. Any mention must now be a prohibition."""
    for rel in ("neo/core/shared_prompts.py", "neo/core/runner.py"):
        text = (ROOT / rel).read_text()
        assert "neo detach launch" in text, rel
        for line in text.splitlines():
            if "run_in_background" in line and ("(Bash run_in_background" in line):
                pytest.fail(f"{rel} still recommends run_in_background: {line!r}")


# ------------------------------------------------------------------ launcher

def _wait(pred, secs=20):
    end = time.time() + secs
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.1)
    return False


@pytest.fixture
def jobenv(tmp_path, monkeypatch):
    wake = tmp_path / "wakes.jsonl"
    monkeypatch.setenv("ECHO_DETACH_FAKE_WAKE", str(wake))
    monkeypatch.setenv("NEO_DETACH_NO_CRON", "1")
    monkeypatch.setenv("ECHO_DETACH_SPOOL", str(tmp_path / "spool"))
    monkeypatch.setenv("ECHO_TASK_NUMBER", "3051")
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws, wake


def _wakes(p: Path):
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def test_launch_runs_detached_writes_markers_and_wakes_the_thread(jobenv):
    ws, wake = jobenv
    r = subprocess.run([sys.executable, str(DETACH), "launch", "suite", "--cwd", str(ws),
                        "--", "sh", "-c", "echo hello; exit 3"],
                       capture_output=True, text=True, env=os.environ.copy(), timeout=30)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    jd = Path(out["dir"])
    assert _wait(lambda: (jd / "DONE").exists())
    assert (jd / "exit").read_text().strip() == "3"
    assert "hello" in (jd / "log").read_text()
    # DONE comes before the finish wake is sent: give it time to arrive.
    _wait(lambda: sum("task" in x for x in _wakes(wake)) >= 3)
    every = _wakes(wake)
    w = [x for x in every if "task" in x]
    # a fallback check-in + a start check at launch, one finish wake on the task
    assert [x["task"] for x in w] == [3051, 3051, 3051]
    assert "Check-in" in w[0]["text"] and w[0]["delay"] == 45 * 60
    assert "START CHECK" in w[1]["text"]
    assert "exit 3" in w[2]["text"]
    # the runner started, so it cancelled the start check
    assert {"cancel": w[1]["id"]} in every
    st = json.loads(subprocess.run([sys.executable, str(DETACH), "status", "suite",
                                    "--cwd", str(ws)], capture_output=True, text=True,
                                   env=os.environ.copy()).stdout)
    assert st[0]["done"] and st[0]["exit"] == 3
    # The env file carries the turn token: owner-only.
    assert oct((jd / "env.json").stat().st_mode & 0o777) == "0o600"


def test_the_job_outlives_the_launcher_process(jobenv):
    ws, _ = jobenv
    r = subprocess.run([sys.executable, str(DETACH), "launch", "sleeper", "--cwd", str(ws),
                        "--", "sleep", "2"], capture_output=True, text=True,
                       env=os.environ.copy(), timeout=30)
    jd = Path(json.loads(r.stdout)["dir"])
    # The launcher has exited; the job is still running in its own session.
    assert _wait(lambda: (jd / "pid").exists(), 10)
    pid = int((jd / "pid").read_text())
    assert os.getsid(pid) != os.getsid(0)
    assert _wait(lambda: (jd / "DONE").exists(), 15)


def test_a_running_job_name_cannot_be_launched_twice(jobenv):
    ws, _ = jobenv
    env = os.environ.copy()
    subprocess.run([sys.executable, str(DETACH), "launch", "dup", "--cwd", str(ws),
                    "--", "sleep", "3"], capture_output=True, text=True, env=env, timeout=30)
    again = subprocess.run([sys.executable, str(DETACH), "launch", "dup", "--cwd", str(ws),
                            "--", "true"], capture_output=True, text=True, env=env, timeout=30)
    assert again.returncode != 0 and "already" in (again.stderr + again.stdout)


def test_spool_starts_queued_jobs_and_flags_dead_ones(jobenv, monkeypatch):
    ws, wake = jobenv
    import detach

    monkeypatch.setattr(detach, "ensure_cron", lambda: True)
    out = detach.cmd_launch("viacron", ["sh", "-c", "echo spooled"], cwd=ws, check_in_min=5)
    jd = Path(out["dir"])
    assert out["launcher"] == "cron" and not (jd / "pid").exists()
    detach.cmd_spool()  # what the cron tick does
    assert _wait(lambda: (jd / "DONE").exists())
    # DONE comes before the wake is sent: a tick in between keeps the entry.
    assert _wait(lambda: detach.cmd_spool() == 0
                 and not list(Path(os.environ["ECHO_DETACH_SPOOL"]).glob("*.json")))

    # A job whose runner vanished without DONE is reported as died.
    out = detach.cmd_launch("ghost", ["true"], cwd=ws, check_in_min=5)
    gd = Path(out["dir"])
    job = json.loads((gd / "job.json").read_text())
    job.update(state="running", runner_pid=2 ** 22 + 12345)
    (gd / "job.json").write_text(json.dumps(job))
    detach.cmd_spool()
    assert (gd / "DONE").exists() and (gd / "exit").read_text().strip() == "died"
    assert any("died" in w["text"] for w in _wakes(wake))


def test_bad_names_are_refused(jobenv):
    ws, _ = jobenv
    r = subprocess.run([sys.executable, str(DETACH), "launch", "../x", "--cwd", str(ws),
                        "--", "true"], capture_output=True, text=True, env=os.environ.copy())
    assert r.returncode != 0
