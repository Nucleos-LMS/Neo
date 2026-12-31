"""Storage tests for the topic-router columns.

Verifies the `last_topic_summary` column on `threads`, plus
`list_open_threads_for_user` which the router uses to assemble its
candidate list.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path


from neo.core.storage import Store  # noqa: E402


def _fresh_store():
    f = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    f.close()
    return Store(Path(f.name)), Path(f.name)


def test_last_topic_summary_round_trips():
    store, path = _fresh_store()
    try:
        now = int(time.time())
        store.save_session(
            thread_ts="111.0", session_uuid="S",
            channel_id="D", user_id="U", now=now,
        )
        assert store.get_last_topic_summary("111.0") is None
        store.set_last_topic_summary("111.0", "Quarterly planning")
        assert store.get_last_topic_summary("111.0") == "Quarterly planning"
        # Update overwrites cleanly.
        store.set_last_topic_summary("111.0", "Launch plan only")
        assert store.get_last_topic_summary("111.0") == "Launch plan only"
    finally:
        os.unlink(path)


def test_last_topic_summary_is_truncated_to_protect_db():
    """A 50KB Slack paste should not become a 50KB summary row."""
    store, path = _fresh_store()
    try:
        now = int(time.time())
        store.save_session(
            thread_ts="x", session_uuid="S", channel_id="D",
            user_id="U", now=now,
        )
        huge = "A" * 5000
        store.set_last_topic_summary("x", huge)
        got = store.get_last_topic_summary("x")
        assert got is not None
        assert len(got) <= 500
    finally:
        os.unlink(path)


def test_list_open_threads_for_user_returns_freshest_first():
    """The router will only look at the top N — order matters."""
    store, path = _fresh_store()
    try:
        now = int(time.time())
        store.save_session(
            thread_ts="oldest", session_uuid="S1", channel_id="D",
            user_id="U", now=now - 3600,
        )
        store.save_session(
            thread_ts="newest", session_uuid="S2", channel_id="D",
            user_id="U", now=now - 30,
        )
        store.save_session(
            thread_ts="middle", session_uuid="S3", channel_id="D",
            user_id="U", now=now - 600,
        )
        rows = store.list_open_threads_for_user("U")
        assert [r["thread_ts"] for r in rows] == ["newest", "middle", "oldest"]
    finally:
        os.unlink(path)


def test_list_open_threads_excludes_specified_thread():
    """When routing a brand-new DM, the new (top-level) thread_ts is
    excluded from candidates so the router never matches against itself."""
    store, path = _fresh_store()
    try:
        now = int(time.time())
        store.save_session(
            thread_ts="me", session_uuid="S1", channel_id="D",
            user_id="U", now=now,
        )
        store.save_session(
            thread_ts="other", session_uuid="S2", channel_id="D",
            user_id="U", now=now - 60,
        )
        rows = store.list_open_threads_for_user("U", exclude_thread_ts="me")
        ids = [r["thread_ts"] for r in rows]
        assert "me" not in ids
        assert "other" in ids
    finally:
        os.unlink(path)


def test_list_open_threads_respects_max_age():
    """Old threads (>24h by default) are not surfaced as candidates."""
    store, path = _fresh_store()
    try:
        now = int(time.time())
        store.save_session(
            thread_ts="stale", session_uuid="S",
            channel_id="D", user_id="U", now=now - 100_000,
        )
        rows = store.list_open_threads_for_user("U", max_age_secs=86400)
        assert rows == []
        rows = store.list_open_threads_for_user("U", max_age_secs=200_000)
        assert [r["thread_ts"] for r in rows] == ["stale"]
    finally:
        os.unlink(path)


def test_list_open_threads_is_per_user():
    store, path = _fresh_store()
    try:
        now = int(time.time())
        store.save_session(
            thread_ts="mine", session_uuid="S1", channel_id="D",
            user_id="U", now=now,
        )
        store.save_session(
            thread_ts="theirs", session_uuid="S2", channel_id="D",
            user_id="OTHER", now=now,
        )
        rows = store.list_open_threads_for_user("U")
        assert [r["thread_ts"] for r in rows] == ["mine"]
    finally:
        os.unlink(path)


def test_list_open_threads_respects_limit():
    store, path = _fresh_store()
    try:
        now = int(time.time())
        for i in range(10):
            store.save_session(
                thread_ts=f"t{i}", session_uuid="S",
                channel_id="D", user_id="U", now=now - i,
            )
        rows = store.list_open_threads_for_user("U", limit=3)
        assert len(rows) == 3
    finally:
        os.unlink(path)


def test_list_open_threads_carries_topic_summary():
    """The router needs `last_topic_summary` in the candidate dict so it
    can render it into the prompt."""
    store, path = _fresh_store()
    try:
        now = int(time.time())
        store.save_session(
            thread_ts="t", session_uuid="S",
            channel_id="D", user_id="U", now=now,
        )
        store.set_last_topic_summary("t", "Launch plan")
        rows = store.list_open_threads_for_user("U")
        assert rows[0]["last_topic_summary"] == "Launch plan"
    finally:
        os.unlink(path)
