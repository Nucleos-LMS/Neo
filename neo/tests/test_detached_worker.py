"""Regression test for the detached-worker spawn.

Real attempt being replicated: TWICE in this session Alex's in-flight
Slack thread was killed because I restarted the Slack channel service while a
Claude subprocess was running. SIGTERM propagated through the systemd
control group and murdered the Claude child mid-MCP-call.

The fix has two halves:
  1. runner.py spawns Claude with start_new_session=True so the child
     gets its own process group, immune to control-group SIGTERMs.
  2. systemd unit declares KillMode=process so `systemctl restart` only
     signals the main Slack channel pid, not the entire cgroup tree.

These tests pin BOTH halves so the rule "Don't restart the Slack channel during
active threads" stops being a tripwire and becomes structural.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock



def test_run_claude_spawns_with_new_session():
    """The Popen call MUST pass start_new_session=True so the child detaches
    from the parent's process group. Without this, systemd's default
    KillMode=control-group reaches the Claude subprocess on restart."""
    from neo.core import runner

    captured_kwargs: dict = {}

    class FakeProc:
        pid = 9999
        returncode = 0
        stdout = None
        stderr = None
        def wait(self, timeout=None):
            self.returncode = 0
        def poll(self):
            # Tail-thread checks poll() to know when child has exited.
            # Returning 0 immediately tells it to do final-drain + return.
            return 0
        def kill(self):
            pass

    def fake_popen(cmd, **kwargs):
        captured_kwargs.update(kwargs)
        proc = FakeProc()
        # New file-redirect runner: stdout is a file handle, stderr is a pipe.
        # Provide a minimal stderr stream that yields nothing.
        import io
        proc.stderr = io.StringIO("")
        return proc

    with patch.object(subprocess, "Popen", side_effect=fake_popen):
        runner.run_claude(
            system_job="triage", prompt="hello",
            workspace=Path("/tmp/test_detached_ws"),
            timeout_sec=1,
        )

    assert captured_kwargs.get("start_new_session") is True, (
        "runner.py MUST spawn with start_new_session=True so Claude "
        "subprocesses survive a Slack channel service restart. See the "
        "twice-broken rule: don't kill Alex's in-flight threads."
    )


def _bot_unit_path() -> Path:
    """The repo's Slack-channel systemd unit (neo-slack.service), resolved
    relative to this tree."""
    p = (Path(__file__).resolve().parents[2] / "neo" / "install" / "units"
         / "optional" / "neo-slack.service")
    assert p.exists(), f"no Slack-channel systemd unit at {p}"
    return p


def test_systemd_unit_uses_killmode_process():
    """The bot's service unit MUST declare KillMode=process so systemd
    only signals the main pid on stop, not the whole cgroup."""
    unit_path = _bot_unit_path()
    contents = unit_path.read_text()
    # Tolerant match: KillMode=process anywhere in the [Service] block
    assert "KillMode=process" in contents, (
        f"{unit_path} must declare KillMode=process. Without it, systemd's "
        f"default KillMode=control-group reaps in-flight Claude subprocesses."
    )


def test_systemd_unit_does_not_set_conflicting_killmode():
    """Defensive: catch a future edit that adds a wrong KillMode line which
    overrides our process directive."""
    unit_path = _bot_unit_path()
    contents = unit_path.read_text()
    bad_settings = ["KillMode=mixed", "KillMode=control-group", "KillMode=none"]
    for bad in bad_settings:
        assert bad not in contents, (
            f"{unit_path} must NOT set {bad} — that would re-enable cgroup "
            f"kill and break detached workers."
        )
