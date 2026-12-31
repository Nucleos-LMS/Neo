"""Regression tests for Bug C — voice inbound calls inheriting Alex's
most-recent Slack thread.

For an inbound call, server.py used a synthetic thread_ts ('voice-CA...')
because the call had no upstream Slack thread. bg_task_runner queried
Slack for that synthetic ID, got nothing, and the slow-brain confabulated
that MCP tools weren't wired in (Bug B as a downstream of Bug C).

Fix: Store.get_most_recent_thread_for_user() lets server.py inherit
Alex's freshest Slack working thread for inbound calls, so slow-brain
gets REAL prior context.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path


from neo.core.storage import Store  # noqa: E402


def test_returns_most_recent_thread_for_user():
    """Multiple threads for Alex → the one with the latest last_seen_at wins."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = Path(f.name)
    try:
        store = Store(db_path)
        now = int(time.time())
        # Older thread
        store.save_session(
            thread_ts="111.0", session_uuid="S1",
            channel_id="D_CHAN_A", user_id="UEXAMPLE01", now=now - 3600,
        )
        # Newer thread
        store.save_session(
            thread_ts="222.0", session_uuid="S2",
            channel_id="D_CHAN_B", user_id="UEXAMPLE01", now=now - 60,
        )
        ts, channel = store.get_most_recent_thread_for_user("UEXAMPLE01")
        assert ts == "222.0"
        assert channel == "D_CHAN_B"
    finally:
        os.unlink(db_path)


def test_returns_none_if_no_recent_thread():
    """If user has no thread or all are too old, return (None, None) so
    server.py falls back to synthetic — no spurious context injection."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = Path(f.name)
    try:
        store = Store(db_path)
        # No threads at all
        ts, channel = store.get_most_recent_thread_for_user("UEXAMPLE01")
        assert ts is None
        assert channel is None

        # Old thread (>24h)
        store.save_session(
            thread_ts="111.0", session_uuid="S",
            channel_id="D", user_id="UEXAMPLE01", now=int(time.time()) - 100_000,
        )
        ts, channel = store.get_most_recent_thread_for_user(
            "UEXAMPLE01", max_age_secs=86400,
        )
        assert ts is None, "thread older than max_age must be excluded"
    finally:
        os.unlink(db_path)


def test_per_user_isolation():
    """Other users' threads must not leak into Alex's lookup. The Slack channel is
    single-user today but storage is multi-user-shaped."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = Path(f.name)
    try:
        store = Store(db_path)
        now = int(time.time())
        store.save_session(
            thread_ts="111.0", session_uuid="S1",
            channel_id="D_OTHER", user_id="U_OTHER", now=now,
        )
        ts, _ = store.get_most_recent_thread_for_user("UEXAMPLE01")
        assert ts is None, "must not return another user's thread"
    finally:
        os.unlink(db_path)


def test_max_age_window_is_configurable():
    """30-min window for testing, 24h for production. Both must work."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = Path(f.name)
    try:
        store = Store(db_path)
        now = int(time.time())
        # Thread 45 min old
        store.save_session(
            thread_ts="111.0", session_uuid="S",
            channel_id="D", user_id="U", now=now - 2700,
        )
        ts, _ = store.get_most_recent_thread_for_user("U", max_age_secs=1800)
        assert ts is None, "thread older than 30min must be excluded"
        ts, _ = store.get_most_recent_thread_for_user("U", max_age_secs=3600)
        assert ts == "111.0", "thread within 60min must be returned"
    finally:
        os.unlink(db_path)
