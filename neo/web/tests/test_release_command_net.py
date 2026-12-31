"""The net that stops a test from starting the real delayed release command.

The commands here name a harmless script in tmp_path that only writes a
marker, so a broken net shows up as a failing test, never as a release run.
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
NET = sys.modules["_neo_release_command_net"]


def _engine(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / "neo_promote.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def harmless(tmp_path):
    script, marker = tmp_path / "neo_promote.py", tmp_path / "ran"
    script.write_text(f"open({str(marker)!r}, 'w').close()\n")
    return script, marker


def test_the_real_retry_is_stopped_before_it_starts(harmless, monkeypatch):
    """Through the engine's own arming code, under a module name no fixture
    patches, and inside the suppress(Exception) main() wraps it in."""
    script, marker = harmless
    engine = _engine("_engine_under_the_net")
    monkeypatch.setattr(engine, "__file__", str(script))
    monkeypatch.setattr(engine, "ENV_RETRY_DELAY_SECS", 0)
    args = argparse.Namespace(branch="selfmod/x-2026-12-26", approver=None, task=None,
                              check=False, no_restart=False, env_retry_attempt=1)
    with pytest.raises(pytest.fail.Exception, match="REAL delayed release command"):
        with contextlib.suppress(Exception):
            engine._maybe_arm_env_retry(
                args, {"ok": False, "environmental": True, "refused": "pending"})
    seen = NET.take()                # taken here, or the fixture fails this test
    assert len(seen) == 1 and "test_the_real_retry_is_stopped" in seen[0]
    assert not marker.exists()


def test_ordinary_commands_still_run(harmless):
    script, marker = harmless
    subprocess.run([sys.executable, str(script)], check=True)
    assert marker.exists() and NET.take() == []


@pytest.mark.parametrize("args,hit", [
    (["bash", "-c", 'sleep 300; exec "$@"', "--", "py", "/x/tools/neo_promote.py",
      "--branch", "selfmod/x", "--env-retry-attempt", "2"], True),
    ("sleep 5; python3 tools/neo_promote.py --env-retry-attempt 2", True),
    (["python3", "tools/neo_promote.py", "--branch", "selfmod/x", "--check"], False),
    (["git", "grep", "--", "--env-retry-attempt"], False),
])
def test_what_counts_as_the_retry(args, hit):
    assert NET.is_release_retry(args) is hit
