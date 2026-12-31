"""arch-4 task_kind column: schema, migration, backfill, writers,
recall filter, reaper per-kind timeouts, retention sweep.

The voice-side wiring of task_kind through bg_task_runner is covered by
tests in neo/channels/voice/tests/test_task_kind_writers.py; this file pins
the DB-side contract and the Slack-channel-side writers (bot, voice_webhook).
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

import pytest


from neo.core.storage import Store  # noqa: E402


def _fresh_store() -> tuple[Store, Path]:
    f = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    f.close()
    return Store(Path(f.name)), Path(f.name)


# ---- Schema: columns + CHECK + indexes ---------------------------------


def test_task_kind_column_exists_on_fresh_db():
    """Acceptance criterion: tasks table has task_kind column."""
    store, path = _fresh_store()
    try:
        with sqlite3.connect(str(path)) as c:
            cols = {
                row[1]: row[3] for row in
                c.execute("PRAGMA table_info(tasks)").fetchall()
            }
        assert "task_kind" in cols
        # cols[name] is the 'notnull' flag (1 = NOT NULL)
        assert cols["task_kind"] == 1, "task_kind must be NOT NULL"
    finally:
        os.unlink(path)


def test_thread_kind_column_exists_on_fresh_db():
    """Acceptance criterion: threads table has thread_kind column."""
    store, path = _fresh_store()
    try:
        with sqlite3.connect(str(path)) as c:
            cols = {
                row[1]: row[3] for row in
                c.execute("PRAGMA table_info(threads)").fetchall()
            }
        assert "thread_kind" in cols
        assert cols["thread_kind"] == 1, "thread_kind must be NOT NULL"
    finally:
        os.unlink(path)


def test_task_kind_check_rejects_invalid_value():
    """CHECK constraint blocks values outside the allowed enum."""
    store, path = _fresh_store()
    try:
        now = int(time.time())
        with sqlite3.connect(str(path)) as c:
            with pytest.raises(sqlite3.IntegrityError):
                c.execute(
                    """
                    INSERT INTO tasks
                      (thread_ts, session_uuid, user_message,
                       started_at, last_active_at, task_kind)
                    VALUES ('T', 'S', 'x', ?, ?, 'bogus_kind')
                    """,
                    (now, now),
                )
    finally:
        os.unlink(path)


def test_thread_kind_check_rejects_invalid_value():
    store, path = _fresh_store()
    try:
        now = int(time.time())
        with sqlite3.connect(str(path)) as c:
            with pytest.raises(sqlite3.IntegrityError):
                c.execute(
                    """
                    INSERT INTO threads
                      (thread_ts, session_uuid, channel_id, user_id,
                       created_at, last_seen_at, thread_kind)
                    VALUES ('T', 'S', 'C', 'U', ?, ?, 'not_a_kind')
                    """,
                    (now, now),
                )
    finally:
        os.unlink(path)


def test_indexes_created():
    """Acceptance criterion: idx_tasks_kind_active and idx_threads_kind."""
    store, path = _fresh_store()
    try:
        with sqlite3.connect(str(path)) as c:
            idx = {
                row[0] for row in
                c.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            }
        assert "idx_tasks_kind_active" in idx
        assert "idx_threads_kind" in idx
    finally:
        os.unlink(path)


# ---- Migration idempotency ----------------------------------------------


def test_migration_idempotent_on_preexisting_legacy_db():
    """A DB created before arch-4 (no kind columns) must migrate cleanly,
    twice — opening the same DB a second time is a no-op, not an error."""
    f = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    f.close()
    path = Path(f.name)
    try:
        # Simulate a pre-arch-4 DB with the OLD schema only.
        with sqlite3.connect(str(path)) as c:
            c.execute("""CREATE TABLE tasks (
                task_number INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_ts TEXT NOT NULL,
                session_uuid TEXT NOT NULL,
                conversation_id TEXT,
                local_task_id TEXT,
                user_message TEXT NOT NULL,
                summary TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                started_at INTEGER NOT NULL,
                last_active_at INTEGER NOT NULL,
                completed_at INTEGER
            )""")
            c.execute("""CREATE TABLE threads (
                thread_ts TEXT PRIMARY KEY,
                session_uuid TEXT NOT NULL,
                channel_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                last_seen_at INTEGER NOT NULL,
                msg_count INTEGER NOT NULL DEFAULT 0
            )""")
            now = int(time.time())
            c.execute(
                "INSERT INTO tasks (thread_ts, session_uuid, user_message, "
                "started_at, last_active_at) VALUES ('t', 's', 'x', ?, ?)",
                (now, now),
            )
        # First open runs the ALTER TABLEs.
        Store(path)
        # Second open must be a no-op.
        Store(path)
        # Existing row should have been backfilled to 'unknown'.
        with sqlite3.connect(str(path)) as c:
            kinds = c.execute(
                "SELECT task_kind FROM tasks"
            ).fetchall()
        assert kinds == [("unknown",)]
    finally:
        os.unlink(path)


# ---- Backfill -----------------------------------------------------------


def test_backfill_marks_continuation_flush_rows():
    """Tasks whose summary mentions 'continuation flush' should be
    tagged as 'continuation_flush' by the backfill pass."""
    f = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    f.close()
    path = Path(f.name)
    try:
        # Pre-arch-4 schema first so the row pre-exists migration.
        with sqlite3.connect(str(path)) as c:
            c.execute("""CREATE TABLE tasks (
                task_number INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_ts TEXT NOT NULL,
                session_uuid TEXT NOT NULL,
                conversation_id TEXT,
                local_task_id TEXT,
                user_message TEXT NOT NULL,
                summary TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                started_at INTEGER NOT NULL,
                last_active_at INTEGER NOT NULL,
                completed_at INTEGER
            )""")
            c.execute("""CREATE TABLE threads (
                thread_ts TEXT PRIMARY KEY,
                session_uuid TEXT NOT NULL,
                channel_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                last_seen_at INTEGER NOT NULL,
                msg_count INTEGER NOT NULL DEFAULT 0
            )""")
            now = int(time.time())
            c.execute(
                "INSERT INTO tasks (thread_ts, session_uuid, user_message, "
                "summary, started_at, last_active_at) "
                "VALUES ('t', 's', 'flush', 'follow-up after continuation flush', ?, ?)",
                (now, now),
            )
        Store(path)  # triggers migration + backfill
        with sqlite3.connect(str(path)) as c:
            kinds = c.execute("SELECT task_kind FROM tasks").fetchall()
        assert kinds == [("continuation_flush",)]
    finally:
        os.unlink(path)


def test_backfill_marks_test_rows_via_conversation_id():
    f = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    f.close()
    path = Path(f.name)
    try:
        with sqlite3.connect(str(path)) as c:
            c.execute("""CREATE TABLE tasks (
                task_number INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_ts TEXT NOT NULL,
                session_uuid TEXT NOT NULL,
                conversation_id TEXT,
                local_task_id TEXT,
                user_message TEXT NOT NULL,
                summary TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                started_at INTEGER NOT NULL,
                last_active_at INTEGER NOT NULL,
                completed_at INTEGER
            )""")
            c.execute("""CREATE TABLE threads (
                thread_ts TEXT PRIMARY KEY,
                session_uuid TEXT NOT NULL,
                channel_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                last_seen_at INTEGER NOT NULL,
                msg_count INTEGER NOT NULL DEFAULT 0
            )""")
            now = int(time.time())
            c.execute(
                "INSERT INTO tasks (thread_ts, session_uuid, conversation_id, "
                "user_message, started_at, last_active_at) "
                "VALUES ('pytest-thread-1', 's', 'CAtest_xyz', 'x', ?, ?)",
                (now, now),
            )
        Store(path)
        with sqlite3.connect(str(path)) as c:
            row = c.execute("SELECT task_kind FROM tasks").fetchone()
        assert row[0] == "test"
    finally:
        os.unlink(path)


def test_backfill_marks_voice_threads():
    f = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    f.close()
    path = Path(f.name)
    try:
        with sqlite3.connect(str(path)) as c:
            c.execute("""CREATE TABLE threads (
                thread_ts TEXT PRIMARY KEY,
                session_uuid TEXT NOT NULL,
                channel_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                last_seen_at INTEGER NOT NULL,
                msg_count INTEGER NOT NULL DEFAULT 0
            )""")
            c.execute("""CREATE TABLE tasks (
                task_number INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_ts TEXT NOT NULL,
                session_uuid TEXT NOT NULL,
                conversation_id TEXT, local_task_id TEXT,
                user_message TEXT NOT NULL, summary TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                started_at INTEGER NOT NULL,
                last_active_at INTEGER NOT NULL,
                completed_at INTEGER
            )""")
            now = int(time.time())
            c.executemany(
                "INSERT INTO threads (thread_ts, session_uuid, channel_id, "
                "user_id, created_at, last_seen_at) VALUES (?, 's', 'c', 'u', ?, ?)",
                [
                    ("voice-CAaabbcc", now, now),       # → voice_call
                    ("pytest-something", now, now),      # → test
                    ("test-loopback-x", now, now),       # → test
                    ("1700003000.003100", now, now),     # → echo_dm
                ],
            )
        Store(path)
        with sqlite3.connect(str(path)) as c:
            kinds = dict(c.execute(
                "SELECT thread_ts, thread_kind FROM threads"
            ).fetchall())
        assert kinds["voice-CAaabbcc"] == "voice_call"
        assert kinds["pytest-something"] == "test"
        assert kinds["test-loopback-x"] == "test"
        assert kinds["1700003000.003100"] == "echo_dm"
    finally:
        os.unlink(path)


# ---- Writers: get_or_create_task accepts task_kind ---------------------


def test_get_or_create_task_persists_task_kind():
    store, path = _fresh_store()
    try:
        tn, created = store.get_or_create_task(
            thread_ts="T1", session_uuid="S1",
            conversation_id="C", local_task_id="L",
            user_message="hello", now=int(time.time()),
            task_kind="dm_claude",
        )
        assert created
        row = store.get_task(tn)
        assert row["task_kind"] == "dm_claude"
    finally:
        os.unlink(path)


def test_get_or_create_task_default_is_unknown():
    """Existing call sites that haven't been updated yet must still
    work — task_kind defaults to 'unknown' per the permissive-default
    ticket guidance."""
    store, path = _fresh_store()
    try:
        tn, _ = store.get_or_create_task(
            thread_ts="T", session_uuid="S",
            conversation_id="C", local_task_id="L",
            user_message="x", now=int(time.time()),
        )
        assert store.get_task(tn)["task_kind"] == "unknown"
    finally:
        os.unlink(path)


def test_get_or_create_task_upgrades_unknown_on_resume():
    """A task created before its writer was updated (kind=unknown) can
    be upgraded to a real kind by a subsequent resume with an explicit
    task_kind. Prevents 'unknown' rows from sticking around forever."""
    store, path = _fresh_store()
    try:
        tn, _ = store.get_or_create_task(
            thread_ts="T", session_uuid="S",
            conversation_id="C", local_task_id="L",
            user_message="x", now=int(time.time()),
        )
        assert store.get_task(tn)["task_kind"] == "unknown"
        # Resume with explicit kind.
        tn2, _ = store.get_or_create_task(
            thread_ts="T", session_uuid="S",
            conversation_id="C", local_task_id="L",
            user_message="x", now=int(time.time()),
            task_kind="voice_bg",
        )
        assert tn2 == tn
        assert store.get_task(tn)["task_kind"] == "voice_bg"
    finally:
        os.unlink(path)


def test_get_or_create_task_resume_does_not_downgrade_real_kind():
    """A row already tagged voice_bg must NOT be downgraded to unknown
    by a caller that forgot to pass a kind."""
    store, path = _fresh_store()
    try:
        tn, _ = store.get_or_create_task(
            thread_ts="T", session_uuid="S",
            conversation_id="C", local_task_id="L",
            user_message="x", now=int(time.time()),
            task_kind="voice_bg",
        )
        store.get_or_create_task(
            thread_ts="T", session_uuid="S",
            conversation_id="C", local_task_id="L",
            user_message="x", now=int(time.time()),
        )
        assert store.get_task(tn)["task_kind"] == "voice_bg"
    finally:
        os.unlink(path)


# ---- Writers: save_session accepts thread_kind -------------------------


def test_save_session_persists_thread_kind():
    store, path = _fresh_store()
    try:
        store.save_session(
            thread_ts="T1", session_uuid="S1",
            channel_id="C", user_id="U", now=int(time.time()),
            thread_kind="echo_dm",
        )
        with sqlite3.connect(str(path)) as c:
            row = c.execute(
                "SELECT thread_kind FROM threads WHERE thread_ts = ?",
                ("T1",),
            ).fetchone()
        assert row[0] == "echo_dm"
    finally:
        os.unlink(path)


def test_save_session_upgrades_unknown_kind():
    store, path = _fresh_store()
    try:
        store.save_session(
            thread_ts="T", session_uuid="S",
            channel_id="C", user_id="U", now=int(time.time()),
        )
        # Second save with real kind upgrades.
        store.save_session(
            thread_ts="T", session_uuid="S",
            channel_id="C", user_id="U", now=int(time.time()),
            thread_kind="voice_call",
        )
        with sqlite3.connect(str(path)) as c:
            row = c.execute(
                "SELECT thread_kind FROM threads WHERE thread_ts = ?",
                ("T",),
            ).fetchone()
        assert row[0] == "voice_call"
    finally:
        os.unlink(path)


def test_save_session_does_not_downgrade_real_kind():
    """An accidental save_session() without thread_kind must not erase
    a previously-stamped real kind."""
    store, path = _fresh_store()
    try:
        store.save_session(
            thread_ts="T", session_uuid="S",
            channel_id="C", user_id="U", now=int(time.time()),
            thread_kind="voice_call",
        )
        store.save_session(
            thread_ts="T", session_uuid="S",
            channel_id="C", user_id="U", now=int(time.time()),
        )
        with sqlite3.connect(str(path)) as c:
            row = c.execute(
                "SELECT thread_kind FROM threads WHERE thread_ts = ?",
                ("T",),
            ).fetchone()
        assert row[0] == "voice_call"
    finally:
        os.unlink(path)


# ---- Recall path: kind filter ------------------------------------------


def _seed_task_with_kind(
    path: Path, *, task_number: int, summary: str,
    slack_task_thread_ts: str, task_kind: str,
) -> None:
    now = int(time.time())
    with sqlite3.connect(str(path)) as c:
        c.execute(
            """
            INSERT INTO tasks
              (task_number, thread_ts, session_uuid, user_message, summary,
               started_at, last_active_at, status, slack_task_thread_ts,
               task_kind)
            VALUES (?, 'ct', 'sess', 'msg', ?, ?, ?, 'done', ?, ?)
            """,
            (task_number, summary, now, now, slack_task_thread_ts, task_kind),
        )


def test_find_tasks_by_recent_summary_filters_by_kind():
    """task_recall only matches voice_bg / dm_claude tasks. A
    'test'-kind or 'triage'-kind row with a matching summary must NOT
    come back so test fixtures and triage runs don't pollute the recall
    candidate set."""
    store, path = _fresh_store()
    try:
        _seed_task_with_kind(
            path, task_number=101,
            summary="Draft to Emery about partnership",
            slack_task_thread_ts="t101", task_kind="voice_bg",
        )
        _seed_task_with_kind(
            path, task_number=102,
            summary="Draft to Emery about partnership",
            slack_task_thread_ts="t102", task_kind="test",
        )
        _seed_task_with_kind(
            path, task_number=103,
            summary="Draft to Emery about partnership",
            slack_task_thread_ts="t103", task_kind="triage",
        )
        _seed_task_with_kind(
            path, task_number=104,
            summary="Draft to Emery about partnership",
            slack_task_thread_ts="t104", task_kind="continuation_flush",
        )
        results = store.find_tasks_by_recent_summary("the Emery draft")
        nums = {r[0] for r in results}
        assert 101 in nums, "voice_bg task must be recalled"
        assert 102 not in nums, "test-kind task must NOT be recalled"
        assert 103 not in nums, "triage-kind task must NOT be recalled"
        assert 104 not in nums, (
            "continuation_flush task must NOT be recalled — those are "
            "auto-generated post-task drains, not user referents"
        )
    finally:
        os.unlink(path)


def test_find_tasks_by_recent_summary_finds_dm_claude():
    """DM Claude runs are also valid recall targets."""
    store, path = _fresh_store()
    try:
        _seed_task_with_kind(
            path, task_number=51,
            summary="Slack DM about HubSpot",
            slack_task_thread_ts="t51", task_kind="dm_claude",
        )
        results = store.find_tasks_by_recent_summary("Slack HubSpot")
        assert results and results[0][0] == 51
    finally:
        os.unlink(path)


# ---- Reaper: per-kind timeouts + kind in result ------------------------


def test_list_orphaned_running_tasks_returns_task_kind():
    """The reaper needs the kind to log `kind=` per the acceptance
    criteria — list_orphaned_running_tasks must surface it."""
    store, path = _fresh_store()
    try:
        now = int(time.time())
        tn, _ = store.get_or_create_task(
            thread_ts="T", session_uuid="S", conversation_id="C",
            local_task_id="L", user_message="x", now=now - 600,
            task_kind="dm_claude",
        )
        store.set_task_reaper_fields(
            tn, slack_channel="D", result_jsonl_path="/tmp/x.jsonl",
        )
        orphans = store.list_orphaned_running_tasks(older_than_secs=30)
        assert orphans[0]["task_kind"] == "dm_claude"
    finally:
        os.unlink(path)


def test_reaper_kind_timeouts_apply_per_kind():
    """voice_bg → 180s, dm_claude → 600s, triage → 900s, test → 30s.
    A task aged 200s with kind=voice_bg should reap; the same age with
    kind=dm_claude (whose budget is 600s) should NOT."""
    store, path = _fresh_store()
    try:
        now = int(time.time())
        # voice_bg, 200s old → past 180s budget, must reap
        t_voice, _ = store.get_or_create_task(
            thread_ts="Tv", session_uuid="S", conversation_id="C",
            local_task_id="Lv", user_message="x", now=now - 200,
            task_kind="voice_bg",
        )
        store.set_task_reaper_fields(
            t_voice, slack_channel="D", result_jsonl_path="/tmp/v.jsonl",
        )
        # dm_claude, 200s old → still under 600s, must NOT reap
        t_dm, _ = store.get_or_create_task(
            thread_ts="Td", session_uuid="S", conversation_id="C",
            local_task_id="Ld", user_message="x", now=now - 200,
            task_kind="dm_claude",
        )
        store.set_task_reaper_fields(
            t_dm, slack_channel="D", result_jsonl_path="/tmp/d.jsonl",
        )
        # test, 60s old → past 30s budget, must reap
        t_test, _ = store.get_or_create_task(
            thread_ts="Tt", session_uuid="S", conversation_id="C",
            local_task_id="Lt", user_message="x", now=now - 60,
            task_kind="test",
        )
        store.set_task_reaper_fields(
            t_test, slack_channel="D", result_jsonl_path="/tmp/t.jsonl",
        )
        orphans = store.list_orphaned_running_tasks(
            older_than_secs=30,
            kind_timeouts=Store.DEFAULT_KIND_TIMEOUTS_SECS,
        )
        nums = {o["task_number"] for o in orphans}
        assert t_voice in nums, "voice_bg @200s past 180s budget must reap"
        assert t_dm not in nums, "dm_claude @200s under 600s budget must NOT reap"
        assert t_test in nums, "test @60s past 30s budget must reap"
    finally:
        os.unlink(path)


# ---- Retention: delete test-kind rows after 24h ------------------------


def test_test_kind_task_auto_deleted_after_24h():
    """Acceptance criterion: a test-kind task is auto-deleted after 24h.
    Real-kind tasks of the same age must NEVER be deleted."""
    store, path = _fresh_store()
    try:
        now = int(time.time())
        old = now - 25 * 3600   # 25h old
        fresh = now - 23 * 3600  # 23h old — still inside window
        # Old test row — should be deleted.
        with sqlite3.connect(str(path)) as c:
            c.execute(
                "INSERT INTO tasks (thread_ts, session_uuid, user_message, "
                "started_at, last_active_at, task_kind) "
                "VALUES ('pytest-1', 's', 'x', ?, ?, 'test')",
                (old, old),
            )
            t_old_test = c.execute("SELECT last_insert_rowid()").fetchone()[0]
            # Fresh test row — should stay.
            c.execute(
                "INSERT INTO tasks (thread_ts, session_uuid, user_message, "
                "started_at, last_active_at, task_kind) "
                "VALUES ('pytest-2', 's', 'x', ?, ?, 'test')",
                (fresh, fresh),
            )
            t_fresh_test = c.execute("SELECT last_insert_rowid()").fetchone()[0]
            # Old voice_bg row — must NOT be deleted.
            c.execute(
                "INSERT INTO tasks (thread_ts, session_uuid, user_message, "
                "started_at, last_active_at, task_kind) "
                "VALUES ('voice-CAreal', 's', 'x', ?, ?, 'voice_bg')",
                (old, old),
            )
            t_old_real = c.execute("SELECT last_insert_rowid()").fetchone()[0]
            # Old triage row — must NOT be deleted.
            c.execute(
                "INSERT INTO tasks (thread_ts, session_uuid, user_message, "
                "started_at, last_active_at, task_kind) "
                "VALUES ('triage-1', 's', 'x', ?, ?, 'triage')",
                (old, old),
            )
            t_old_triage = c.execute("SELECT last_insert_rowid()").fetchone()[0]

        deleted = store.delete_test_tasks_older_than(max_age_secs=86400)
        assert deleted == 1, "exactly the old test row must have been swept"
        with sqlite3.connect(str(path)) as c:
            remaining = {
                r[0] for r in c.execute("SELECT task_number FROM tasks").fetchall()
            }
        assert t_old_test not in remaining, "stale test row must be gone"
        assert t_fresh_test in remaining, "fresh test row must remain"
        assert t_old_real in remaining, "real voice_bg row must NEVER be swept"
        assert t_old_triage in remaining, "triage row must NEVER be swept"
    finally:
        os.unlink(path)
