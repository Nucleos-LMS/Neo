"""Regression tests for stale-session auto-recovery.

A voice call's background task crashes at spawn:

  bg_task error: claude exited with code 1: No conversation found with
  session ID: 22222222-2222-2222-2222-222222222222

The session UUID stored in state.db for that thread pointed at a Claude
session whose on-disk JSONL had been pruned. claude --resume failed
immediately, and the caller was never told.

Fix in runner.py: detect 'No conversation found with session ID' in the
spawn error, drop the --resume, retry once with a fresh session UUID.
The caller's save_session() captures the new session for next time.
"""
from __future__ import annotations

import sys
from pathlib import Path



def _read_runner_source() -> str:
    return (Path(__file__).resolve().parents[2] / "neo" / "core" / "runner.py").read_text()


def test_runner_has_is_retry_recursion_guard():
    """run_claude must accept a `_is_retry` kwarg so recursive calls
    can prevent infinite recursion."""
    src = _read_runner_source()
    assert "_is_retry: bool = False" in src, (
        "run_claude must declare `_is_retry: bool = False` to prevent "
        "infinite recursion on stale-session recovery"
    )


def test_runner_recovers_from_session_not_found():
    """The error string from claude must trigger a retry without --resume."""
    src = _read_runner_source()
    assert "No conversation found with session ID" in src, (
        "runner.py must check for 'No conversation found with session ID' "
        "in the error to trigger stale-session recovery"
    )


def test_runner_retry_drops_resume_and_uuid():
    """The retry call must pass resume=False and session_uuid=None to
    mint a fresh session — otherwise the same stale UUID would keep
    returning the same error in a tight loop. Marker evolved:
    the retry log was generalized to "auto-retry fresh: session=%s
    reason=%s" when MCP-starvation recovery joined session-reaped
    recovery on the same retry path."""
    src = _read_runner_source()
    # Find the recursion call via the unified retry-fresh log marker
    retry_block_start = src.find("auto-retry fresh")
    assert retry_block_start > 0, (
        "runner.py must log 'auto-retry fresh' before recursing"
    )
    return_start = src.find("return run_claude(", retry_block_start)
    assert return_start > 0
    # Block ends at the next ) after the kwargs
    return_end = src.find("        )", return_start)
    return_block = src[return_start:return_end]
    assert "session_uuid=None" in return_block, (
        "retry must pass session_uuid=None (fresh)"
    )
    assert "resume=False" in return_block, (
        "retry must pass resume=False (no --resume flag)"
    )
    assert "_is_retry=True" in return_block, (
        "retry must set _is_retry=True to prevent further recursion"
    )


def test_runner_does_not_retry_when_already_retried():
    """If we're already in a retry (_is_retry=True), don't retry again
    on a second 'session not found' — that'd loop forever."""
    src = _read_runner_source()
    # The if-condition guarding the retry: pull the whole conditional
    # block, including the `if (` through its closing `):`.
    retry_block_start = src.find("# Stale-session auto-recovery")
    assert retry_block_start > 0
    if_block_end = src.find("):\n", retry_block_start)
    assert if_block_end > 0
    guard = src[retry_block_start:if_block_end]
    assert "not _is_retry" in guard, (
        "retry guard must check `not _is_retry` to bound recursion"
    )


def test_runner_does_not_retry_on_unrelated_errors():
    """Other errors (timeout, binary not found, etc) must NOT trigger
    the stale-session retry — only 'No conversation found' does."""
    src = _read_runner_source()
    retry_block_start = src.find("# Stale-session auto-recovery")
    if_block_end = src.find("):\n", retry_block_start)
    guard = src[retry_block_start:if_block_end]
    assert "No conversation found with session ID" in guard, (
        "retry must be gated on the specific session-not-found string"
    )
