"""Pre-kill wrap-up query.

A turn hitting CLAUDE_TIMEOUT used to be SIGKILLed cold, losing all inline
work. The rule: THE KILLER MUST QUERY THE MAIN FIRST — at the soft deadline
(timeout - grace) the runner drops ``.echo-wrapup-request`` in the workspace,
a PostToolUse hook surfaces it to the model once, and only after the grace
window does the hard kill land. These tests pin that contract.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch



def _fake_proc(wait_behaviors):
    """A fake Popen whose wait() pops scripted behaviors: 'timeout' raises
    TimeoutExpired, 'exit' returns cleanly."""

    class FakeProc:
        pid = 4242
        returncode = 0
        stderr = None
        killed = False

        def __init__(self):
            import io

            self.stderr = io.StringIO("")
            self._script = list(wait_behaviors)

        def wait(self, timeout=None):
            step = self._script.pop(0) if self._script else "exit"
            if step == "timeout":
                raise subprocess.TimeoutExpired(cmd="claude", timeout=timeout)
            self.returncode = 0

        def poll(self):
            return 0

        def kill(self):
            self.killed = True

    return FakeProc()


def _run(tmp_path, wait_behaviors, timeout_sec):
    from neo.core import runner

    proc = _fake_proc(wait_behaviors)
    with patch.object(subprocess, "Popen", return_value=proc):
        result = runner.run_claude(
            system_job="triage", prompt="hello", workspace=tmp_path, timeout_sec=timeout_sec,
        )
    return proc, result


def test_soft_deadline_drops_wrapup_request_then_kills(tmp_path):
    """Long run that never finishes: the wrap-up request MUST be written at
    the soft deadline, and the hard kill + annotated error follow."""
    from neo.core import runner

    proc, result = _run(tmp_path, ["timeout", "timeout"], timeout_sec=1800)
    req = tmp_path / runner._WRAPUP_REQUEST
    assert req.exists(), "soft deadline must drop .echo-wrapup-request"
    text = req.read_text()
    assert "background" in text and "LAST line" in text, (
        "the wrap-up message must tell the model to detach work to "
        "background processes and keep the progress card as the last line"
    )
    assert proc.killed, "hard kill must still land after the grace window"
    assert result.error and "wrap-up query was delivered" in result.error


def test_wrapup_grace_lets_run_finish_cleanly(tmp_path):
    """Run that heeds the query and exits during grace: no kill, no error."""
    proc, result = _run(tmp_path, ["timeout", "exit"], timeout_sec=1800)
    assert not proc.killed, "a run that finishes during grace must NOT be killed"
    assert not result.error


def test_short_runs_keep_single_phase_kill(tmp_path):
    """timeout_sec below 3x grace: old behavior — no wrap-up request."""
    from neo.core import runner

    proc, result = _run(tmp_path, ["timeout", "timeout"], timeout_sec=60)
    assert not (tmp_path / runner._WRAPUP_REQUEST).exists()
    assert proc.killed
    assert result.error and "exceeded 60s timeout" in result.error


def test_hook_installed_and_fires_once(tmp_path):
    """The PostToolUse hook lands in settings.local.json (NOT settings.json,
    which workspace_guard owns), fires exactly once, and re-arming clears
    stale flags."""
    from neo.core import runner

    runner._arm_wrapup_query(tmp_path)
    settings = json.loads(
        (tmp_path / ".claude" / "settings.local.json").read_text())
    hooks = settings["hooks"]["PostToolUse"]
    assert len(hooks) == 1
    runner._arm_wrapup_query(tmp_path)  # idempotent — no duplicate entry
    settings = json.loads(
        (tmp_path / ".claude" / "settings.local.json").read_text())
    assert len(settings["hooks"]["PostToolUse"]) == 1

    hook_py = tmp_path / ".claude" / "echo_wrapup_hook.py"
    payload = json.dumps({"tool_name": "Bash", "tool_input": {}})
    # No request yet -> silent pass-through.
    r = subprocess.run(["python3", str(hook_py)], input=payload,
                       capture_output=True, text=True)
    assert r.returncode == 0
    # Request present -> exit 2 (stderr reaches the model), exactly once.
    (tmp_path / runner._WRAPUP_REQUEST).write_text(
        runner._WRAPUP_MESSAGE.format(grace=240))
    r = subprocess.run(["python3", str(hook_py)], input=payload,
                       capture_output=True, text=True)
    assert r.returncode == 2 and "TIME CAP" in r.stderr
    r = subprocess.run(["python3", str(hook_py)], input=payload,
                       capture_output=True, text=True)
    assert r.returncode == 0, "the query must fire once, not on every call"
    # Re-arm clears both flags so a stale request can't fire on a fresh run.
    runner._arm_wrapup_query(tmp_path)
    assert not (tmp_path / runner._WRAPUP_REQUEST).exists()
    assert not (tmp_path / runner._WRAPUP_NOTIFIED).exists()


def test_guard_settings_json_untouched(tmp_path):
    """workspace_guard owns .claude/settings.json and deletes it on
    super-admin turns — the wrap-up hook must live in settings.local.json
    and never write settings.json."""
    from neo.core import runner

    runner._arm_wrapup_query(tmp_path)
    assert not (tmp_path / ".claude" / "settings.json").exists()
