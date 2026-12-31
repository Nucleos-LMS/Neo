"""SDK/CLI parity check (tools/claude_parity.py).

The incident this guards: `claude --version` on the box looked
current while every session ran a months-old CLI bundled inside
claude-agent-sdk. The check must (a) read what the venvs actually hold,
(b) warn on cross-venv drift, and (c) never block a deploy — warn-only.

Paths are relative to __file__ — the promotion gate runs this suite in a
detached worktree, and a hardcoded install path would test the
DEPLOYED tree instead of the candidate.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "tools"))

import claude_parity  # noqa: E402

APP_VENV = claude_parity.VENVS[0]   # the one app venv (<home>/.venv)
OTHER_VENV = "extra/.venv"


def _info(sdk_a="0.2.153", sdk_b="0.2.153", cli_a="2.1.273", cli_b="2.1.273",
          path="2.1.273"):
    return {
        "path_claude_bin": "/usr/bin/claude",
        "path_claude": path,
        "venvs": {
            APP_VENV: {"exists": True, "sdk": sdk_a,
                       "bundled_path": "x", "bundled": cli_a},
            # a second venv the check may be pointed at (drift is cross-venv)
            OTHER_VENV: {"exists": True, "sdk": sdk_b,
                         "bundled_path": "y", "bundled": cli_b},
        },
    }


# -- parsing ---------------------------------------------------------------

def test_parse_cli_version_shapes():
    assert claude_parity.parse_cli_version("2.1.273 (Claude Code)") == "2.1.273"
    assert claude_parity.parse_cli_version("v2.1.273-beta.1\n") == "2.1.273-beta.1"
    assert claude_parity.parse_cli_version("") is None
    assert claude_parity.parse_cli_version(None) is None
    assert claude_parity.parse_cli_version("no digits here") is None


def test_sdk_version_from_dist_info():
    assert claude_parity.sdk_version_from_dist_info(
        "claude_agent_sdk-0.2.153.dist-info") == "0.2.153"
    assert claude_parity.sdk_version_from_dist_info("requests-2.31.0.dist-info") is None


# -- assess(): the drift rules that bit us --------------------------------

def test_matching_versions_warn_nothing():
    warnings, notes = claude_parity.assess(_info())
    assert warnings == []
    assert notes == []


def test_sdk_disagreement_across_venvs_warns():
    warnings, _ = claude_parity.assess(_info(sdk_b="0.2.131"))
    assert any("DISAGREE" in w and "claude-agent-sdk" in w for w in warnings)


def test_bundled_cli_disagreement_warns():
    warnings, _ = claude_parity.assess(_info(cli_b="2.1.223"))
    assert any("bundled CLI versions DISAGREE" in w for w in warnings)


def test_path_binary_newer_than_sessions_is_the_2026_09_16_note():
    # the exact misread: PATH says new, sessions run old — a NOTE naming it
    _, notes = claude_parity.assess(_info(cli_a="2.1.223", cli_b="2.1.223",
                                          path="2.1.269"))
    assert any("does not describe what Neo executes" in n for n in notes)


def test_missing_sdk_warns_sessions_cannot_run():
    info = _info()
    info["venvs"][APP_VENV]["sdk"] = None
    warnings, _ = claude_parity.assess(info)
    assert any(f"NOT installed in {APP_VENV}" in w for w in warnings)


def test_missing_bundled_cli_warns():
    info = _info()
    info["venvs"][APP_VENV]["bundled"] = None
    warnings, _ = claude_parity.assess(info)
    assert any("bundled CLI missing or unreadable" in w for w in warnings)


def test_absent_venv_is_a_note_not_a_warning():
    info = _info()
    info["venvs"][OTHER_VENV] = {"exists": False}
    warnings, notes = claude_parity.assess(info)
    assert any("not present on this checkout" in n for n in notes)
    assert not any(OTHER_VENV in w for w in warnings)


# -- gather(): reads the tree it is pointed at ----------------------------

def test_gather_reads_dist_info_and_bundled(tmp_path):
    sp = tmp_path / APP_VENV / "lib/python3.12/site-packages"
    (sp / "claude_agent_sdk-0.2.140.dist-info").mkdir(parents=True)
    bundled = sp / "claude_agent_sdk/_bundled/claude"
    bundled.parent.mkdir(parents=True)
    bundled.write_text("#!/bin/sh\necho 9.9.9\n")
    bundled.chmod(0o755)
    info = claude_parity.gather(tmp_path, run=lambda p: f"ran:{Path(p).name}")
    v = info["venvs"][APP_VENV]
    assert v["sdk"] == "0.2.140"
    assert v["bundled"] == "ran:claude"
    assert set(info["venvs"]) == set(claude_parity.VENVS)


# -- warn-only contract ----------------------------------------------------

def test_main_returns_zero_even_when_the_check_crashes(monkeypatch, capsys):
    def boom(repo, run=None):
        raise RuntimeError("synthetic")
    monkeypatch.setattr(claude_parity, "gather", boom)
    assert claude_parity.main(["--repo", "/nonexistent"]) == 0
    assert "check itself failed" in capsys.readouterr().err


def test_script_exits_zero_from_the_shell(tmp_path):
    p = subprocess.run(
        [sys.executable, str(REPO / "tools" / "claude_parity.py"),
         "--repo", str(tmp_path)],
        capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    assert "parity" in p.stdout


def test_postdeploy_smoke_invokes_the_parity_check():
    body = (REPO / "tools" / "postdeploy_smoke.sh").read_text()
    assert "claude_parity.py" in body
    # warn-only wiring: the call must not be able to fail the smoke script
    line = next(l for l in body.splitlines() if "claude_parity.py" in l)
    assert "||" in line or "WARNING" in line
