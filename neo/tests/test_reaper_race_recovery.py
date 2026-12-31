"""Regression tests for the reaper-race fix.

Real failure: a task finished microseconds after the Slack channel was
restarted for the OAuth-env fix. The boot-time reaper saw the JSONL
existed but the result event hadn't been flushed yet, so it logged
"no result event yet (still running?); skipping" and moved on. The
result event landed milliseconds later, but nobody was watching
anymore — Alex's reply was stuck in the JSONL until manual revival.

Two-part fix in bot.py:
  1. recover_orphaned_tasks: when a task has no result event AND its
     JSONL was modified within the last 30s, sleep 5s and retry once.
     Catches the immediate post-restart flush window.
  2. _start_deferred_reaper: spawn a background thread that re-runs
     recover_orphaned_tasks every 30s for 5 minutes post-boot. Catches
     detached children that complete deeper into the restart-recovery
     window.

Static + structural tests — verify both paths exist and have the
right defaults.
"""
from __future__ import annotations

import sys
from pathlib import Path
def _bot_source() -> str:
    return (Path(__file__).resolve().parents[2] / "neo/channels/slack/bot.py").read_text()


def test_reaper_retries_on_fresh_jsonl():
    """When a task has no result event but its JSONL was modified
    very recently, the reaper must wait briefly and retry once. The
    restart-race window is small (single seconds); a short wait + retry
    catches it without slowing healthy reaps meaningfully."""
    src = _bot_source()
    reaper_idx = src.find("def recover_orphaned_tasks(")
    assert reaper_idx > 0
    # The retry block should appear within the function body
    body_end = src.find("\ndef ", reaper_idx + 1)
    body = src[reaper_idx:body_end]
    # Must reference jsonl mtime check
    assert "Path(jsonl).stat().st_mtime" in body, (
        "reaper must check jsonl mtime to detect freshness"
    )
    # Must wait briefly when fresh
    assert "time.sleep(" in body, (
        "reaper must sleep briefly before retry on fresh jsonl"
    )
    # Must call replay_jsonl twice (initial + retry)
    assert body.count("replay_jsonl(jsonl)") >= 2, (
        "reaper must call replay_jsonl again after the wait"
    )


def test_reaper_freshness_threshold_is_under_60s():
    """The freshness threshold must be tight (<60s) — older orphans
    are likely from a previous run, not the current restart-race."""
    src = _bot_source()
    reaper_idx = src.find("def recover_orphaned_tasks(")
    body_end = src.find("\ndef ", reaper_idx + 1)
    body = src[reaper_idx:body_end]
    # Look for the threshold comparison
    assert "jsonl_age < 30.0" in body or "jsonl_age < 60" in body or \
           "jsonl_age < 30" in body, (
        "fresh-jsonl threshold must be <= 60s to scope the wait+retry "
        "to the actual restart-race window"
    )


def test_deferred_reaper_function_exists():
    """The deferred re-reap thread function must be defined and
    callable from main()."""
    src = _bot_source()
    assert "def _start_deferred_reaper(" in src
    # And called from main()
    main_idx = src.find("def main():")
    assert main_idx > 0
    main_end = src.find("\nif __name__", main_idx)
    main_body = src[main_idx:main_end]
    assert "_start_deferred_reaper()" in main_body, (
        "main() must call _start_deferred_reaper after the boot-time reap"
    )


def test_deferred_reaper_default_window():
    """30s interval × 5 min = 10 cycles. Long enough to catch
    stragglers that take a few minutes to complete after the restart
    triggered them; short enough that the thread doesn't outlive its
    usefulness (further restart-races caught by next boot)."""
    from neo.channels.slack import bot  # imports OK since we don't call main()
    import inspect
    sig = inspect.signature(bot._start_deferred_reaper)
    assert sig.parameters["interval_sec"].default == 30
    assert sig.parameters["duration_sec"].default == 300


def test_deferred_reaper_runs_in_daemon_thread():
    """The thread must be daemon=True so it doesn't block process
    shutdown (e.g. systemctl stop)."""
    src = _bot_source()
    fn_idx = src.find("def _start_deferred_reaper(")
    fn_end = src.find("\ndef ", fn_idx + 1)
    body = src[fn_idx:fn_end]
    assert "daemon=True" in body, (
        "_start_deferred_reaper must spawn its thread as daemon"
    )
    assert ".start()" in body, "thread must actually be started"


def test_deferred_reaper_calls_recover_orphaned_tasks():
    """The thread body must invoke the same recover_orphaned_tasks
    function the boot-time reaper uses — no logic drift between paths."""
    src = _bot_source()
    fn_idx = src.find("def _start_deferred_reaper(")
    fn_end = src.find("\ndef ", fn_idx + 1)
    body = src[fn_idx:fn_end]
    assert "recover_orphaned_tasks()" in body


def test_deferred_reaper_starts_before_socket_handler():
    """The deferred reaper must be started BEFORE
    SocketModeHandler.start() (which blocks main thread). Otherwise
    it'd never run."""
    src = _bot_source()
    main_idx = src.find("def main():")
    main_end = src.find("\nif __name__", main_idx)
    main_body = src[main_idx:main_end]
    deferred_pos = main_body.find("_start_deferred_reaper")
    handler_pos = main_body.find("SocketModeHandler")
    assert deferred_pos > 0
    assert handler_pos > 0
    assert deferred_pos < handler_pos, (
        "_start_deferred_reaper must be called BEFORE SocketModeHandler.start() "
        "(which blocks)"
    )
