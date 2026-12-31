"""Storage tests for the task-recall routing path.

Verifies the helpers `get_task_by_number` and `find_tasks_by_recent_summary`
plus the `slack_task_thread_ts` column migration. The voice-side recall
logic in `voice-pipecat/bg_task_runner.py::_resolve_existing_task_thread`
is exercised by tests in `neo/channels/voice/tests/test_task_recall_routing.py`;
this file pins the DB-side contract those helpers depend on.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path


from neo.core.storage import Store, _tokenize_for_match  # noqa: E402


def _fresh_store() -> tuple[Store, Path]:
    f = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    f.close()
    return Store(Path(f.name)), Path(f.name)


def _insert_task(
    path: Path,
    *,
    task_number: int,
    thread_ts: str = "call_thread",
    summary: str = "",
    slack_task_thread_ts: str | None = None,
    last_active_at: int | None = None,
    task_kind: str = "voice_bg",
) -> None:
    """Direct DB insert for seeding test fixtures — bypasses
    get_or_create_task so we can pin specific task_numbers + columns.
    Default task_kind = 'voice_bg' so recall (which filters to
    voice_bg/dm_claude) sees these rows; pass an explicit kind to
    exercise the filter."""
    if last_active_at is None:
        last_active_at = int(time.time())
    conn = sqlite3.connect(str(path))
    conn.execute(
        """
        INSERT INTO tasks
          (task_number, thread_ts, session_uuid, user_message, summary,
           started_at, last_active_at, status, slack_task_thread_ts, task_kind)
        VALUES (?, ?, 'sess', 'msg', ?, ?, ?, 'done', ?, ?)
        """,
        (task_number, thread_ts, summary, last_active_at, last_active_at,
         slack_task_thread_ts, task_kind),
    )
    conn.commit()
    conn.close()


# ---- Migration ----------------------------------------------------------


def test_slack_task_thread_ts_column_exists():
    """The recall path can't store its routing decision without this
    column — the migration must apply on a fresh DB."""
    store, path = _fresh_store()
    try:
        conn = sqlite3.connect(str(path))
        cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        conn.close()
        assert "slack_task_thread_ts" in cols, cols
    finally:
        os.unlink(path)


def test_migration_is_idempotent_on_preexisting_db():
    """Reopening the same DB must not crash; the ALTER guard checks
    PRAGMA before adding the column."""
    store, path = _fresh_store()
    try:
        # Second open exercises the migration block against an already-
        # migrated table — must be a no-op, no exception.
        Store(path)
        Store(path)
    finally:
        os.unlink(path)


# ---- get_task_by_number -------------------------------------------------


def test_get_task_by_number_returns_slack_task_thread_ts():
    store, path = _fresh_store()
    try:
        _insert_task(
            path, task_number=251, summary="Draft to Emery",
            slack_task_thread_ts="t251",
        )
        row = store.get_task_by_number(251)
        assert row is not None
        assert row["task_number"] == 251
        assert row["slack_task_thread_ts"] == "t251"
        assert row["summary"] == "Draft to Emery"
    finally:
        os.unlink(path)


def test_get_task_by_number_returns_none_for_missing():
    store, path = _fresh_store()
    try:
        assert store.get_task_by_number(99999) is None
    finally:
        os.unlink(path)


# ---- find_tasks_by_recent_summary --------------------------------------


def test_find_tasks_by_recent_summary_high_overlap():
    """Emery-draft prompt matches the Emery-draft task summary above the
    Jaccard threshold and returns its (task_number, summary, thread)."""
    store, path = _fresh_store()
    try:
        _insert_task(
            path, task_number=251, summary="Draft to Emery about partnership",
            slack_task_thread_ts="t251",
        )
        results = store.find_tasks_by_recent_summary("the Emery draft")
        assert results, "expected at least one match"
        assert results[0][0] == 251
        assert results[0][2] == "t251"
    finally:
        os.unlink(path)


def test_find_tasks_by_recent_summary_low_overlap_filtered_out():
    """Unrelated prompts must NOT route into a stale task's thread —
    Jaccard below min_overlap is dropped."""
    store, path = _fresh_store()
    try:
        _insert_task(
            path, task_number=42, summary="Draft to Emery about partnership",
            slack_task_thread_ts="t42",
        )
        results = store.find_tasks_by_recent_summary(
            "schedule a meeting with Drew"
        )
        assert results == []
    finally:
        os.unlink(path)


def test_find_tasks_by_recent_summary_ranks_by_score():
    """When multiple summaries clear the threshold, the highest-scoring
    one wins so the recall picks the best candidate. Task 11's summary
    exactly matches the prompt's content tokens (Jaccard = 1.0); task
    10's summary is missing 'draft'/'intro' so its score is lower."""
    store, path = _fresh_store()
    try:
        _insert_task(
            path, task_number=10, summary="Emery partnership",
            slack_task_thread_ts="t10",
        )
        _insert_task(
            path, task_number=11,
            summary="Emery draft partnership intro",
            slack_task_thread_ts="t11",
        )
        results = store.find_tasks_by_recent_summary(
            "Emery draft partnership intro"
        )
        # Task 11 has higher Jaccard overlap with the prompt.
        assert results[0][0] == 11, f"expected task 11 first, got {results}"
    finally:
        os.unlink(path)


def test_find_tasks_by_recent_summary_excludes_tasks_without_thread():
    """Tasks lacking slack_task_thread_ts (e.g. pre-migration rows or
    tasks that ran before the task-thread feature shipped) can't be
    routed into — must be filtered out of the candidate set."""
    store, path = _fresh_store()
    try:
        _insert_task(
            path, task_number=7, summary="Draft to Emery",
            slack_task_thread_ts=None,
        )
        results = store.find_tasks_by_recent_summary("the Emery draft")
        assert results == []
    finally:
        os.unlink(path)


def test_find_tasks_by_recent_summary_respects_max_age_days():
    """Old tasks (>7d by default) shouldn't be matched — Alex's referent
    is almost certainly a recent one."""
    store, path = _fresh_store()
    try:
        old_ts = int(time.time()) - 30 * 86400
        _insert_task(
            path, task_number=99, summary="Draft to Emery about partnership",
            slack_task_thread_ts="t99", last_active_at=old_ts,
        )
        results = store.find_tasks_by_recent_summary("the Emery draft")
        assert results == []
        # Widening the window finds it.
        results = store.find_tasks_by_recent_summary(
            "the Emery draft", max_age_days=365
        )
        assert results and results[0][0] == 99
    finally:
        os.unlink(path)


def test_find_tasks_by_recent_summary_empty_query():
    """Defensive: empty/whitespace prompt returns no matches, not a
    division-by-zero on the Jaccard score."""
    store, path = _fresh_store()
    try:
        _insert_task(
            path, task_number=1, summary="any summary",
            slack_task_thread_ts="t1",
        )
        assert store.find_tasks_by_recent_summary("") == []
        assert store.find_tasks_by_recent_summary("   ") == []
    finally:
        os.unlink(path)


# ---- _tokenize_for_match (internal helper) -----------------------------


def test_tokenize_drops_stop_words_and_punctuation():
    toks = _tokenize_for_match("The Emery draft, and the partnership pitch!")
    assert "emery" in toks
    assert "draft" in toks
    assert "partnership" in toks
    assert "pitch" in toks
    assert "the" not in toks
    assert "and" not in toks


def test_tokenize_lowercases():
    assert _tokenize_for_match("EMERY") == {"emery"}


def test_tokenize_empty_returns_empty_set():
    assert _tokenize_for_match("") == set()
    assert _tokenize_for_match("the of and") == set()


# ---- update_task slack_task_thread_ts -----------------------------------


def test_update_task_sets_slack_task_thread_ts():
    """The recall path stamps the recalled thread on the NEW task row
    via update_task. Verify the column round-trips."""
    store, path = _fresh_store()
    try:
        _insert_task(path, task_number=300, summary="something")
        store.update_task(300, slack_task_thread_ts="t300_routed")
        row = store.get_task_by_number(300)
        assert row["slack_task_thread_ts"] == "t300_routed"
    finally:
        os.unlink(path)
