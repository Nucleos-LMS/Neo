"""The voice check after a restart: "could not run" is not "failed".

Every neo-voice restart logged POSTDEPLOY SMOKE FAILED. The voice
venv ships without pytest, so the check never ran and nothing was wrong. These
drive the real scripts (tools/preflight_smoke.sh step f, and
tools/postdeploy_smoke.sh around it) with a stand-in voice venv python.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO / "tools" / "preflight_smoke.sh"


def run_preflight(steps, env_overrides, repo=None):
    env = dict(os.environ)
    env["PREFLIGHT_STEPS"] = steps
    if repo is not None:
        env["PREFLIGHT_REPO"] = str(repo)
    env.update(env_overrides)
    return subprocess.run(
        ["bash", str(_SCRIPT)],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def _fake_systemctl(tmp_path) -> Path:
    sc = tmp_path / "bin" / "systemctl"
    sc.parent.mkdir(parents=True, exist_ok=True)
    sc.write_text(
        '#!/usr/bin/env bash\n'
        'exit 0\n'
    )
    sc.chmod(0o755)
    return sc


def _voice_py(tmp_path, body: str) -> dict:
    py = tmp_path / "voice-python"
    py.write_text(f"#!/bin/sh\n{body}\n")
    py.chmod(0o755)
    return {"NEO_VOICE_PYTHON": str(py), "PREFLIGHT_CRED_DIR": str(tmp_path),
            "PREFLIGHT_VOICE_CMD": ""}


def _voice_test(tmp_path, body: str) -> None:
    d = tmp_path / "neo" / "channels" / "voice" / "tests"
    d.mkdir(parents=True)
    (d / "test_pstn_unified.py").write_text(body)


# A real interpreter that cannot see pytest: -S leaves site-packages out.
_NO_PYTEST = f'exec "{sys.executable}" -S -E "$@"'
_WITH_PYTEST = f'exec "{sys.executable}" "$@"'


def test_voice_without_pytest_could_not_run(tmp_path):
    _voice_test(tmp_path, "def test_x():\n    assert False\n")
    r = run_preflight("f", _voice_py(tmp_path, _NO_PYTEST), repo=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "PREFLIGHT COULD NOT RUN: voice synthetic: pytest is not installed" in r.stderr
    assert "PREFLIGHT FAIL" not in r.stderr
    # ...and it is not reported as a pass either.
    assert "OK: voice" not in r.stdout
    assert "PREFLIGHT PASSED (could not run: voice synthetic" in r.stdout


def test_voice_without_its_tests_could_not_run(tmp_path):
    r = run_preflight("f", _voice_py(tmp_path, _WITH_PYTEST), repo=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "test_pstn_unified.py is not in this install" in r.stderr


def test_voice_real_failure_still_fails(tmp_path):
    _voice_test(tmp_path, "def test_x():\n    assert False\n")
    r = run_preflight("f", _voice_py(tmp_path, _WITH_PYTEST), repo=tmp_path)
    assert r.returncode != 0
    assert "PREFLIGHT FAIL: voice synthetic check failed" in r.stderr


def test_voice_import_error_still_fails(tmp_path):
    # A dependency missing from the voice venv is a voice fault, not a missing tool.
    _voice_test(tmp_path, "import no_such_voice_dependency\n\ndef test_x():\n    pass\n")
    r = run_preflight("f", _voice_py(tmp_path, _WITH_PYTEST), repo=tmp_path)
    assert r.returncode != 0
    assert "COULD NOT RUN" not in r.stderr


def test_voice_broken_python_still_fails(tmp_path):
    _voice_test(tmp_path, "def test_x():\n    pass\n")
    r = run_preflight("f", _voice_py(tmp_path, "exit 1"), repo=tmp_path)
    assert r.returncode != 0
    assert "voice venv python does not run" in r.stderr


def test_voice_pass_passes(tmp_path):
    _voice_test(tmp_path, "def test_x():\n    pass\n")
    r = run_preflight("f", _voice_py(tmp_path, _WITH_PYTEST), repo=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "PREFLIGHT OK: voice synthetic" in r.stdout and "COULD NOT RUN" not in r.stderr


def test_the_voice_test_the_gate_names_exists():
    # Step f named a test file that had been deleted, so it could only fail.
    named = re.search(r'test_file="([^"]+)"', _SCRIPT.read_text()).group(1)
    if not (_REPO / "neo" / "channels" / "voice" / "tests").is_dir():
        pytest.skip("an installed Neo ships without the voice tests")
    assert (_REPO / "neo" / "channels" / "voice" / named).is_file()


def _postdeploy_voice(tmp_path, py_body: str):
    """The real postdeploy + preflight scripts for neo-voice, in a small tree."""
    tools = tmp_path / "tools"
    tools.mkdir()
    for n in ("postdeploy_smoke.sh", "preflight_smoke.sh"):
        shutil.copy(_REPO / "tools" / n, tools / n)
    for n in ("tree_drift.py", "claude_parity.py", "neo_promote.py"):
        (tools / n).write_text("")
    log = tmp_path / "pd.log"
    env = {"PATH": "/usr/bin:/bin", "POSTDEPLOY_SETTLE_SECS": "0",
           "POSTDEPLOY_AUDIT_LOG": str(log), "NEO_DATA": str(tmp_path / "d"),
           "PREFLIGHT_SYSTEMCTL": str(_fake_systemctl(tmp_path)),
           "PREFLIGHT_SERVICES": "neo-voice.service"}
    env.update(_voice_py(tmp_path, py_body))
    env["PREFLIGHT_CRED_DIR"] = str(tmp_path / "none")
    r = subprocess.run(["bash", str(tools / "postdeploy_smoke.sh"), "neo-voice.service"],
                       capture_output=True, text=True, timeout=60, env=env)
    assert r.returncode == 0
    return r, (log.read_text() if log.exists() else "")


def test_postdeploy_voice_without_pytest_logs_could_not_run(tmp_path):
    _voice_test(tmp_path, "def test_x():\n    assert False\n")
    r, log = _postdeploy_voice(tmp_path, _NO_PYTEST)
    assert "COULD NOT RUN for neo-voice.service: voice synthetic: pytest" in log, r.stderr
    assert "FAILED" not in log + r.stderr
    assert "neo-voice.service OK" not in r.stdout


def test_postdeploy_voice_real_failure_logs_failed(tmp_path):
    _voice_test(tmp_path, "def test_x():\n    assert False\n")
    _r, log = _postdeploy_voice(tmp_path, _WITH_PYTEST)
    assert "POSTDEPLOY SMOKE FAILED for neo-voice.service" in log
