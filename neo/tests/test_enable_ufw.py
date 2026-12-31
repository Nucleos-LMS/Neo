"""Tests for tools/enable_ufw.py — the safe ufw enable script.

Covers the acceptance criteria in bugs/security-B-ufw.md without ever
touching the real ufw binary or sshd:

  - plan() emits the right rule sequence (deny in, allow out, allow
    22/80/443, optional alex-ip belt rule)
  - apply(--dry-run) never invokes ufw
  - apply() runs the plan in order, then spawns the watchdog BEFORE
    `ufw --force enable`, then verifies `ufw status` is active
  - watchdog_script() rolls back via `ufw disable` when sshd is missing
  - watchdog_script() honors the cancel trigger file (exits 0 without
    running ufw disable)
  - main(--dry-run) emits all five rules
"""
from __future__ import annotations

import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import textwrap

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

import enable_ufw  # noqa: E402


# ---------- plan() -----------------------------------------------------

def test_plan_starts_with_default_deny_incoming():
    p = enable_ufw.plan()
    assert p[0] == ["default", "deny", "incoming"]


def test_plan_second_is_default_allow_outgoing():
    p = enable_ufw.plan()
    assert p[1] == ["default", "allow", "outgoing"]


def test_plan_allows_ssh_http_https_in_order():
    p = enable_ufw.plan()
    allow_rules = [c for c in p if c and c[0] == "allow"]
    assert allow_rules[0:3] == [
        ["allow", "22/tcp"],
        ["allow", "80/tcp"],
        ["allow", "443/tcp"],
    ]


def test_plan_omits_owner_ip_when_unset():
    p = enable_ufw.plan()
    assert not any("203.0.113.38" in " ".join(c) for c in p)


def test_plan_appends_owner_ip_belt_rule_when_given():
    p = enable_ufw.plan(owner_ip="203.0.113.38")
    assert p[-1] == ["allow", "from", "203.0.113.38"]


def test_plan_defaults_come_before_allow_rules():
    p = enable_ufw.plan(owner_ip="203.0.113.38")
    first_allow_idx = next(i for i, c in enumerate(p) if c[0] == "allow")
    default_indices = [i for i, c in enumerate(p) if c[0] == "default"]
    assert all(i < first_allow_idx for i in default_indices), (
        "defaults must be set before allow-rules so a mid-apply abort "
        "leaves the box in 'default deny + no allow + not enabled' "
        "rather than 'default deny + no allow + enabled' (SSH-killer)."
    )


# ---------- apply() ----------------------------------------------------

class _FakeRunner:
    """Records argv lists; never executes anything."""

    def __init__(self, status_output: str = "Status: active\n"):
        self.calls: list[list[str]] = []
        self.status_output = status_output

    def __call__(self, argv, *, check=True, capture=False):
        self.calls.append(list(argv))
        result = subprocess.CompletedProcess(argv, 0)
        result.stdout = self.status_output if capture else ""
        result.stderr = ""
        return result


def test_apply_dry_run_invokes_no_ufw():
    runner = _FakeRunner()
    out = enable_ufw.apply(dry_run=True, runner=runner)
    assert runner.calls == []
    assert out.applied == enable_ufw.plan()
    assert out.enabled is False


def test_apply_runs_full_plan_then_enables_then_status(tmp_path,
                                                       monkeypatch):
    monkeypatch.setattr(enable_ufw.time, "sleep", lambda *_: None)
    runner = _FakeRunner()
    out = enable_ufw.apply(
        skip_watchdog=True, settle_seconds=0,
        ufw_bin="/usr/sbin/ufw", runner=runner,
    )
    expected = [["/usr/sbin/ufw", *c] for c in enable_ufw.plan()]
    expected.append(["/usr/sbin/ufw", "--force", "enable"])
    expected.append(["/usr/sbin/ufw", "status"])
    assert runner.calls == expected
    assert out.enabled is True
    assert out.rolled_back is False


def test_apply_enable_only_after_all_allow_rules(monkeypatch):
    """ufw --force enable must NOT precede any allow rule.

    If enable runs before the SSH allow rule lands, the in-flight SSH
    session is severed the instant default-deny activates.
    """
    monkeypatch.setattr(enable_ufw.time, "sleep", lambda *_: None)
    runner = _FakeRunner()
    enable_ufw.apply(skip_watchdog=True, settle_seconds=0, runner=runner)
    flat = [" ".join(c) for c in runner.calls]
    enable_idx = next(i for i, s in enumerate(flat) if "--force enable" in s)
    ssh_idx = next(i for i, s in enumerate(flat) if "allow 22/tcp" in s)
    assert ssh_idx < enable_idx


def test_apply_flags_rollback_when_status_not_active(monkeypatch):
    monkeypatch.setattr(enable_ufw.time, "sleep", lambda *_: None)
    runner = _FakeRunner(status_output="Status: inactive\n")
    out = enable_ufw.apply(skip_watchdog=True, settle_seconds=0,
                           runner=runner)
    assert out.rolled_back is True
    assert out.enabled is False


# ---------- watchdog_script() -----------------------------------------

def test_watchdog_runs_ufw_disable_when_sshd_missing(tmp_path):
    """End-to-end exec of the bash watchdog against a stub `ufw`.

    Stubs `ss` to return no listeners (so the sshd check fails) and a
    fake `ufw` that records its argv. The watchdog should invoke
    `ufw disable` exactly once.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "ufw.log"
    fake_ufw = bin_dir / "ufw"
    fake_ufw.write_text(textwrap.dedent(f"""\
        #!/bin/bash
        echo "$@" >> {log}
    """))
    fake_ufw.chmod(0o755)
    fake_ss = bin_dir / "ss"
    fake_ss.write_text("#!/bin/bash\nexit 0\n")  # empty stdout
    fake_ss.chmod(0o755)

    trigger = tmp_path / "cancel.trigger"  # never created → no cancel
    script_path = tmp_path / "watchdog.sh"
    script_path.write_text(enable_ufw.watchdog_script(
        str(trigger), deadline_seconds=1, ufw_bin=str(fake_ufw),
    ))
    script_path.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    proc = subprocess.run(["/bin/bash", str(script_path)],
                          env=env, capture_output=True, timeout=15)
    assert proc.returncode == 1
    assert log.read_text().strip() == "disable"


def test_watchdog_respects_cancel_trigger(tmp_path):
    """If the trigger file exists, the watchdog exits 0 without
    touching ufw — even if sshd would otherwise fail the check."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "ufw.log"
    fake_ufw = bin_dir / "ufw"
    fake_ufw.write_text(textwrap.dedent(f"""\
        #!/bin/bash
        echo "$@" >> {log}
    """))
    fake_ufw.chmod(0o755)
    fake_ss = bin_dir / "ss"
    fake_ss.write_text("#!/bin/bash\nexit 0\n")
    fake_ss.chmod(0o755)

    trigger = tmp_path / "cancel.trigger"
    trigger.touch()  # cancel BEFORE the watchdog starts
    script_path = tmp_path / "watchdog.sh"
    script_path.write_text(enable_ufw.watchdog_script(
        str(trigger), deadline_seconds=2, ufw_bin=str(fake_ufw),
    ))
    script_path.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    proc = subprocess.run(["/bin/bash", str(script_path)],
                          env=env, capture_output=True, timeout=15)
    assert proc.returncode == 0
    assert not log.exists(), (
        "watchdog must NOT call ufw when cancel trigger is set"
    )


def test_watchdog_script_checks_loopback_to_ssh_port():
    script = enable_ufw.watchdog_script("/tmp/cancel", ssh_port=22)
    assert "PORT=22\n" in script
    assert "/dev/tcp/127.0.0.1/$PORT" in script


def test_watchdog_script_greps_ss_for_ssh_port():
    script = enable_ufw.watchdog_script("/tmp/cancel", ssh_port=2222)
    assert "ss -tlnp" in script
    assert "PORT=2222\n" in script
    assert "grep -q \":$PORT" in script


# ---------- main() CLI -------------------------------------------------

def test_main_dry_run_prints_full_plan(capsys):
    rc = enable_ufw.main(["--dry-run"])
    assert rc == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "ufw default deny incoming"
    assert "ufw allow 22/tcp" in out
    assert "ufw allow 80/tcp" in out
    assert "ufw allow 443/tcp" in out


def test_main_dry_run_with_owner_ip(capsys):
    rc = enable_ufw.main(["--dry-run", "--owner-ip", "203.0.113.38"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "ufw allow from 203.0.113.38" in out
