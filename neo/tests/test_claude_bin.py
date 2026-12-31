"""A first-install failure, pinned.

A packaged install has no ``claude`` on PATH and no CLAUDE_BIN: the only
Claude on the box ships inside claude-agent-sdk. The resolver must find it (as
the LAST resort: CLAUDE_BIN still wins), and when nothing resolves the error
must say what was tried.
"""
from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

from neo.core import runner  # noqa: E402


# --------------------------------------------------------------------------- #
# claude binary                                                               #
# --------------------------------------------------------------------------- #

def _exe(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


@pytest.fixture()
def bare_box(tmp_path, monkeypatch):
    """No CLAUDE_BIN, empty HOME, nothing on PATH, no service-home copy."""
    monkeypatch.delenv("CLAUDE_BIN", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", str(tmp_path / "emptybin"))
    monkeypatch.setattr(runner, "_service_home", lambda: str(tmp_path / "svc"))
    monkeypatch.setattr(runner, "_sdk_bundled_claude", lambda: None)
    return tmp_path


def test_the_sdk_bundled_cli_is_found_when_nothing_else_is(bare_box, monkeypatch):
    bundled = _exe(bare_box / "site" / "claude_agent_sdk" / "_bundled" / "claude")
    monkeypatch.setattr(runner, "_sdk_bundled_claude", lambda: bundled)
    assert runner._resolve_claude_bin() == bundled


def test_claude_bin_still_wins_over_the_bundled_cli(bare_box, monkeypatch):
    bundled = _exe(bare_box / "site" / "claude_agent_sdk" / "_bundled" / "claude")
    mine = _exe(bare_box / "opt" / "claude")
    monkeypatch.setattr(runner, "_sdk_bundled_claude", lambda: bundled)
    monkeypatch.setenv("CLAUDE_BIN", mine)
    assert runner._resolve_claude_bin() == mine


def test_the_bundled_cli_is_the_last_candidate():
    labels = [label for label, _ in runner._claude_bin_candidates()]
    assert labels[1] == "CLAUDE_BIN"
    assert labels[-1] == "claude_agent_sdk/_bundled/claude"


def test_find_spec_locates_the_installed_sdk_without_importing_it(tmp_path, monkeypatch):
    pkg = tmp_path / "claude_agent_sdk"
    _exe(pkg / "_bundled" / "claude")
    (pkg / "__init__.py").write_text("raise RuntimeError('must not be imported')\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    for m in [m for m in sys.modules if m.startswith("claude_agent_sdk")]:
        monkeypatch.delitem(sys.modules, m)
    assert runner._sdk_bundled_claude() == str(pkg / "_bundled" / "claude")


def test_nothing_found_names_everything_it_tried(bare_box):
    report = runner.claude_bin_search_report()
    for label in ("CLAUDE_BIN: unset", "PATH: not found",
                  "claude_agent_sdk/_bundled/claude: not found"):
        assert label in report
    assert "Set CLAUDE_BIN" in report


def test_a_missing_binary_turn_error_carries_the_report(bare_box, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    res = runner.run_claude("hi", ws, system_job="triage", claude_bin=str(tmp_path / "not-here"),
                            timeout_sec=5)
    assert res.error.startswith(runner.CLAUDE_BIN_NOT_FOUND)
    assert "tried" in res.error and "CLAUDE_BIN: unset" in res.error
