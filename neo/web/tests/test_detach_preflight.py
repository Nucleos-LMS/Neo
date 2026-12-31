"""A detached job that cannot START is refused (or fixed) at launch.

The bug: a script without the x bit was launched, reported as running, and
exited 127 in cron a minute later. The launch must catch that in the turn that made it.

Paths are relative to this file: the gate runs this in a detached worktree.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _detach():
    spec = importlib.util.spec_from_file_location("detach_preflight_under_test",
                                                  ROOT / "tools" / "detach.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ENV = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}


def test_non_executable_sh_runs_through_bash(tmp_path):
    d = _detach()
    (tmp_path / "retry.sh").write_text("echo hi\n")  # no shebang, no x bit
    cmd, note = d.preflight_command(["./retry.sh", "--n", "3"], tmp_path, ENV)
    assert cmd == ["bash", "./retry.sh", "--n", "3"]
    assert note and "not executable" in note


def test_non_executable_uses_shebang(tmp_path):
    d = _detach()
    (tmp_path / "w").write_text("#!/usr/bin/env python3\nprint(1)\n")
    cmd, note = d.preflight_command(["./w"], tmp_path, ENV)
    assert cmd == ["/usr/bin/env", "python3", "./w"] and note


def test_non_executable_py_uses_this_python(tmp_path):
    d = _detach()
    (tmp_path / "w.py").write_text("print(1)\n")
    cmd, _ = d.preflight_command([str(tmp_path / "w.py")], tmp_path, ENV)
    assert cmd == [sys.executable, str(tmp_path / "w.py")]


def test_unknown_non_executable_is_refused_with_the_fix(tmp_path):
    d = _detach()
    (tmp_path / "job").write_text("echo hi\n")
    with pytest.raises(SystemExit) as e:
        d.preflight_command(["./job"], tmp_path, ENV)
    assert "chmod +x" in str(e.value)


def test_executable_script_is_untouched(tmp_path):
    d = _detach()
    f = tmp_path / "ok.sh"
    f.write_text("#!/bin/bash\necho hi\n")
    f.chmod(0o755)
    assert d.preflight_command(["./ok.sh", "a"], tmp_path, ENV) == (["./ok.sh", "a"], None)


def test_missing_path_refused(tmp_path):
    d = _detach()
    with pytest.raises(SystemExit) as e:
        d.preflight_command(["./nope.sh"], tmp_path, ENV)
    assert "does not exist" in str(e.value)


def test_bare_name_not_on_path_refused(tmp_path):
    d = _detach()
    with pytest.raises(SystemExit) as e:
        d.preflight_command(["definitely-not-a-cmd-xyz"], tmp_path, ENV)
    assert "PATH" in str(e.value)


def test_interpreter_with_missing_script_refused(tmp_path):
    d = _detach()
    with pytest.raises(SystemExit):
        d.preflight_command(["bash", "missing.sh"], tmp_path, ENV)
    (tmp_path / "there.sh").write_text("echo\n")
    assert d.preflight_command(["bash", "there.sh"], tmp_path, ENV)[0] == ["bash", "there.sh"]


def test_python_dash_c_is_not_mistaken_for_a_script(tmp_path):
    d = _detach()
    cmd = ["python3", "-c", "print(1)"]
    assert d.preflight_command(cmd, tmp_path, ENV) == (cmd, None)


def test_launch_refuses_before_queueing(tmp_path, monkeypatch):
    """No job dir, no reminder, no spool entry for a command that cannot start."""
    d = _detach()
    called = []
    monkeypatch.setattr(d, "_wake", lambda *a, **k: called.append("wake"))
    monkeypatch.setattr(d, "ensure_cron", lambda: called.append("cron") or False)
    with pytest.raises(SystemExit):
        d.cmd_launch("x1", ["./nope.sh"], cwd=tmp_path, check_in_min=45)
    assert called == []
    assert not (tmp_path / ".echo-jobs").exists()
