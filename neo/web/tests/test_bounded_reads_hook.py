"""Bounded reads: the few tool shapes that dump a whole file or tree into
the context are refused, everything else is allowed, and errors fail open.

Thread 3557 re-read ~500k cached tokens per turn because every
step carries every earlier tool result. The hook (neo/core/bounded_reads.py)
runs in-process as an SDK PreToolUse hook on every turn — super admin
included — and as a stdin script with the workspace guard's contract
(exit 2 + stderr = deny). These tests drive the SCRIPT as a subprocess, the
way the CLI would, plus the in-process callback and the engine wiring.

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

from neo.core import bounded_reads as br  # noqa: E402

SCRIPT = ROOT / "neo" / "core" / "bounded_reads.py"


@pytest.fixture
def files(tmp_path):
    small = tmp_path / "small.py"
    small.write_text("\n".join(f"line {i}" for i in range(50)) + "\n")
    big = tmp_path / "big.py"
    big.write_text("\n".join(f"line {i}" for i in range(5000)) + "\n")
    (tmp_path / ".claude").mkdir()
    return tmp_path, small, big


def _hook(payload: dict, cwd: Path, env: dict | None = None) -> subprocess.CompletedProcess:
    e = {**os.environ, **(env or {})}
    e.pop("ECHO_BOUNDED_READS", None) if env is None or "ECHO_BOUNDED_READS" not in env else None
    return subprocess.run([sys.executable, str(SCRIPT)], input=json.dumps({"cwd": str(cwd), **payload}),
                          capture_output=True, text=True, env=e, timeout=30)


def _read(path, limit=None):
    ti = {"file_path": str(path)}
    if limit is not None:
        ti["limit"] = limit
    return {"tool_name": "Read", "tool_input": ti}


def _bash(cmd):
    return {"tool_name": "Bash", "tool_input": {"command": cmd}}


# --- Read -------------------------------------------------------------------

def test_an_unbounded_read_of_a_big_file_is_denied_with_the_line_count(files):
    ws, small, big = files
    p = _hook(_read(big), ws)
    assert p.returncode == 2
    assert "read a range: this file is 5000 lines" in p.stderr
    assert "offset/limit" in p.stderr


def test_a_bounded_read_and_a_small_file_are_allowed(files):
    ws, small, big = files
    assert _hook(_read(big, limit=200), ws).returncode == 0
    assert _hook(_read(small), ws).returncode == 0
    assert _hook(_read(ws / "missing.py"), ws).returncode == 0


def test_an_image_or_pdf_is_never_denied_for_its_newline_bytes(files):
    """A screenshot reaches the model as pixels; its stray 0x0A bytes are not
    lines. Counting them blocked every turn from opening an attached PNG
    (a 1640x2360 iPad screenshot was "4547 lines")."""
    ws, small, big = files
    for name in ("shot.png", "shot.JPG", "doc.pdf"):
        p = ws / name
        p.write_bytes(b"\x89PNG\r\n" + b"\n" * 5000)
        assert _hook(_read(p), ws).returncode == 0, name
    blob = ws / "blob.bin"            # unknown suffix, but NUL bytes → binary
    blob.write_bytes(b"\0" + b"\n" * 5000)
    assert _hook(_read(blob), ws).returncode == 0


# --- Bash dumps --------------------------------------------------------------

def test_cat_of_a_big_file_is_denied_but_head_and_pipes_are_allowed(files):
    ws, small, big = files
    assert _hook(_bash(f"cat {big}"), ws).returncode == 2
    assert "cat dumps 5000 lines" in _hook(_bash(f"cat {big}"), ws).stderr
    assert _hook(_bash(f"cat {small}"), ws).returncode == 0
    assert _hook(_bash(f"head -50 {big}"), ws).returncode == 0
    assert _hook(_bash(f"head -n 50 {big}"), ws).returncode == 0
    assert _hook(_bash(f"head -n 2000 {big}"), ws).returncode == 2
    assert _hook(_bash(f"cat {big} | head -n 40"), ws).returncode == 0
    assert _hook(_bash(f"sed -n '10,60p' {big}"), ws).returncode == 0
    assert _hook(_bash(f"sed -n '1,3000p' {big}"), ws).returncode == 2
    assert _hook(_bash(f"cat {big} > /tmp/x"), ws).returncode == 0


def test_recursive_grep_needs_a_bound(files):
    ws, small, big = files
    assert _hook(_bash("grep -rn x ."), ws).returncode == 2
    assert "grep -r without a bound" in _hook(_bash("grep -rn x ."), ws).stderr
    assert _hook(_bash("/bin/grep -rn x ."), ws).returncode == 2
    assert _hook(_bash("grep -rln x ."), ws).returncode == 0
    assert _hook(_bash("grep -rc x ."), ws).returncode == 0
    assert _hook(_bash("grep -rn -m 3 x ."), ws).returncode == 0
    assert _hook(_bash("grep -rn x . | head -n 20"), ws).returncode == 0
    assert _hook(_bash("grep -n x small.py"), ws).returncode == 0      # not recursive


# --- never denied --------------------------------------------------------------

def test_writes_edits_git_and_tests_are_never_denied(files):
    ws, small, big = files
    for payload in (
        {"tool_name": "Edit", "tool_input": {"file_path": str(big), "old_string": "a", "new_string": "b"}},
        {"tool_name": "Write", "tool_input": {"file_path": str(big), "content": "x" * 100000}},
        {"tool_name": "NotebookEdit", "tool_input": {"notebook_path": str(big)}},
        _bash("git diff"),
        _bash("git log --oneline -200"),
        _bash("python3 -m pytest neo/web/tests -q"),
        _bash(f"wc -l {big}"),
        _bash(f"tail -n 5 {big}"),
        _bash("ls -la"),
    ):
        assert _hook(payload, ws).returncode == 0, payload


def test_the_in_process_evaluate_never_denies_a_write_even_on_a_huge_file(files):
    ws, small, big = files
    assert br.evaluate("Write", {"file_path": str(big), "content": "y"}, cwd=str(ws)) is None
    assert br.evaluate("Edit", {"file_path": str(big)}, cwd=str(ws)) is None
    assert br.evaluate("Read", {"file_path": str(big)}, cwd=str(ws)) is not None


# --- kill switch, logging, speed, fail-open --------------------------------------

def test_kill_switch_allows_everything(files):
    ws, small, big = files
    assert _hook(_read(big), ws, env={"ECHO_BOUNDED_READS": "0"}).returncode == 0
    assert _hook(_bash("grep -rn x ."), ws, env={"ECHO_BOUNDED_READS": "0"}).returncode == 0
    assert br.evaluate("Read", {"file_path": str(big)}, cwd=str(ws), env={"ECHO_BOUNDED_READS": "0"}) is None


def test_a_denial_is_logged_once_per_tool(files):
    ws, small, big = files
    _hook(_read(big), ws)
    _hook(_read(big), ws)
    _hook(_bash("grep -rn x ."), ws)
    log = (ws / ".claude" / br.LOG_NAME).read_text().splitlines()
    assert len(log) == 2
    assert log[0].startswith("Read\t") and log[1].startswith("Bash\t")


def test_the_hook_is_fast_and_fails_open_on_garbage(files):
    ws, small, big = files
    t0 = time.perf_counter()
    assert br.evaluate("Read", {"file_path": str(big)}, cwd=str(ws))
    assert (time.perf_counter() - t0) < 0.05
    p = subprocess.run([sys.executable, str(SCRIPT)], input="not json", capture_output=True, text=True, timeout=30)
    assert p.returncode == 0
    assert br.evaluate("Bash", {"command": "cat 'unterminated"}, cwd=str(ws)) is None
    assert br.evaluate("Read", {"file_path": 12345}, cwd=str(ws)) is None


# --- the SDK hook and the engine wiring ------------------------------------------

def test_the_sdk_callback_denies_with_a_reason_and_leaves_allowed_calls_alone(files):
    ws, small, big = files
    cb = br.hook_callback(str(ws))
    out = asyncio.run(cb({"tool_name": "Read", "tool_input": {"file_path": str(big)}}, "t1", None))
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny" and "5000 lines" in hso["permissionDecisionReason"]
    assert asyncio.run(cb({"tool_name": "Read", "tool_input": {"file_path": str(small)}}, "t2", None)) == {}
    assert asyncio.run(cb("garbage", "t3", None)) == {}


def test_the_engine_installs_the_hook_on_both_turn_shapes(monkeypatch, tmp_path):
    from neo.core import engine
    monkeypatch.setenv("ECHO_TURN_USERS", "0")
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    for persistent in (True, False):
        opts = engine.build_claude_options(workspace=tmp_path, requester=None, store=None, system_job="triage",
                                           task_number=1, persistent=persistent)
        hooks = getattr(opts, "hooks", None) or {}
        pre = hooks.get("PreToolUse") or []
        assert pre, f"no PreToolUse hook on persistent={persistent}"
        assert any(getattr(m, "matcher", None) == "Read|Bash" for m in pre)
        if persistent:
            assert hooks.get("PreCompact"), "merging must not drop the PreCompact hook"
    monkeypatch.setenv("ECHO_BOUNDED_READS", "0")
    opts = engine.build_claude_options(workspace=tmp_path, requester=None, store=None, system_job="triage", task_number=1, persistent=True)
    # Other guards (detach_guard) share PreToolUse; only OURS must be gone.
    pre = (getattr(opts, "hooks", None) or {}).get("PreToolUse") or []
    assert not any(getattr(m, "matcher", None) == "Read|Bash" for m in pre)
