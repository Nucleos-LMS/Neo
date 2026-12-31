"""tools/clean_test_task_rows.py must delete fixture-shape orphan rows
without touching real tasks.

Real failure being addressed (bugs/test-isolation-no-prod-leakage.md):
20+ orphan rows in the state DB had thread_ts values
like ``cascade.thread.repro``, ``thread_drain``, ``voice-bgsid`` with
empty summary AND empty slack_task_thread_ts. This cleanup script
removes them; the gate around the deletion is what keeps it idempotent
and prevents collateral damage on real tasks that happen to share a
thread_ts prefix.
"""
from __future__ import annotations

import importlib
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))


@pytest.fixture
def seeded_db(tmp_path):
    """Build a fresh state.db with one fixture-shape orphan row and one
    real row (populated summary + slack_task_thread_ts)."""
    from neo.core.storage import Store  # noqa: WPS433  (path-injected)
    db_path = tmp_path / "state.db"
    store = Store(db_path)

    # Fixture-shape orphan row (matches one of the documented thread_ts
    # patterns, empty summary, empty slack_task_thread_ts).
    fixture_task, _ = store.get_or_create_task(
        thread_ts="cascade.thread.repro",
        session_uuid="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        conversation_id="CAtest_fixture",
        local_task_id=None,
        user_message="seeded fixture row",
        now=1_777_000_000,
        task_kind="test",
    )

    # Real row: populates summary + slack_task_thread_ts (the cleanup's
    # double-empty gate must spare these even if the thread_ts happens
    # to share a prefix with a fixture pattern).
    real_task, _ = store.get_or_create_task(
        thread_ts="1700003000.003100",
        session_uuid="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
        conversation_id="CAreal_call",
        local_task_id=None,
        user_message="real voice task",
        now=1_777_001_000,
        task_kind="voice_bg",
    )
    store.update_task(
        real_task,
        summary="draft Emery follow-up",
        slack_task_thread_ts="1700004000.004100",
    )

    # Edge case: a row whose thread_ts matches a fixture GLOB ("test-*")
    # but that has a populated slack_task_thread_ts — must NOT be deleted.
    populated_test_task, _ = store.get_or_create_task(
        thread_ts="test-edge-case",
        session_uuid="cccccccc-cccc-cccc-cccc-cccccccccccc",
        conversation_id="CAtest_edge",
        local_task_id=None,
        user_message="populated test-prefix row",
        now=1_777_002_000,
        task_kind="test",
    )
    store.update_task(
        populated_test_task,
        slack_task_thread_ts="1778631099.000000",
    )

    return {
        "db_path": db_path,
        "fixture_task": fixture_task,
        "real_task": real_task,
        "populated_test_task": populated_test_task,
    }


def test_cleanup_script_targets_orphans(seeded_db):
    """Run the cleanup with --apply against the seeded DB; verify only
    the orphan fixture row is gone and the real + populated-test rows
    survive."""
    import clean_test_task_rows  # noqa: WPS433  (path-injected)
    importlib.reload(clean_test_task_rows)

    rc = clean_test_task_rows.main(
        ["--apply", "--db", str(seeded_db["db_path"])]
    )
    assert rc == 0

    with sqlite3.connect(seeded_db["db_path"]) as conn:
        # Fixture orphan is gone.
        row = conn.execute(
            "SELECT task_number FROM tasks WHERE task_number = ?",
            (seeded_db["fixture_task"],),
        ).fetchone()
        assert row is None, "fixture orphan row should have been deleted"

        # Real task survives.
        row = conn.execute(
            "SELECT task_number, summary FROM tasks WHERE task_number = ?",
            (seeded_db["real_task"],),
        ).fetchone()
        assert row is not None
        assert row[1] == "draft Emery follow-up"

        # test-* prefix row with populated slack_task_thread_ts survives.
        row = conn.execute(
            "SELECT task_number FROM tasks WHERE task_number = ?",
            (seeded_db["populated_test_task"],),
        ).fetchone()
        assert row is not None


def test_cleanup_script_dry_run_no_deletes(seeded_db):
    """Without --apply the script must NOT delete anything (it's a
    preview by default)."""
    import clean_test_task_rows  # noqa: WPS433
    importlib.reload(clean_test_task_rows)

    rc = clean_test_task_rows.main(["--db", str(seeded_db["db_path"])])
    assert rc == 0

    with sqlite3.connect(seeded_db["db_path"]) as conn:
        # The fixture row is still there in dry-run mode.
        row = conn.execute(
            "SELECT task_number FROM tasks WHERE task_number = ?",
            (seeded_db["fixture_task"],),
        ).fetchone()
        assert row is not None, (
            "dry-run must not delete; --apply is the explicit commit"
        )


def test_cleanup_idempotent(seeded_db):
    """A second --apply pass deletes nothing new (rows are already gone)."""
    import clean_test_task_rows  # noqa: WPS433
    importlib.reload(clean_test_task_rows)
    clean_test_task_rows.main(["--apply", "--db", str(seeded_db["db_path"])])
    with sqlite3.connect(seeded_db["db_path"]) as conn:
        count_before = conn.execute(
            "SELECT COUNT(*) FROM tasks"
        ).fetchone()[0]
    clean_test_task_rows.main(["--apply", "--db", str(seeded_db["db_path"])])
    with sqlite3.connect(seeded_db["db_path"]) as conn:
        count_after = conn.execute(
            "SELECT COUNT(*) FROM tasks"
        ).fetchone()[0]
    assert count_before == count_after
