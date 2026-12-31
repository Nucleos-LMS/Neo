#!/usr/bin/env python3
"""Delete orphan task rows that pytest fixtures wrote to the prod state.db.

Targets only rows whose thread_ts matches a known fixture shape AND whose
`summary` is empty AND whose `slack_task_thread_ts` is empty — that
combination is the signature of a test-fixture insert that leaked through
the gate (real tasks always populate at least one of those fields).

Real failure being addressed (bugs/test-isolation-no-prod-leakage.md):
the prod state.db accumulated 20+ orphan rows
with thread_ts values like ``cascade.thread.repro``,
``thread_drain``, ``voice-bgsid``, all with empty summary and empty
slack_task_thread_ts. Each swarm pytest run added more.

Idempotent: safe to re-run. Dry-run by default; pass --apply to commit.

Usage:
    python3 tools/clean_test_task_rows.py [--apply] [--db /path/to/state.db]
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path


# Fixture-shape thread_ts values the ticket lists explicitly, plus the
# prefixes documented in bg_task_runner._TEST_THREAD_PREFIXES. Wildcard
# matches (e.g. cascade.*) use SQLite GLOB.
EXACT_FIXTURE_THREAD_TS = (
    "cascade.thread.repro",
    "thread_drain",
    "thread_bravo",
    "thread_multi",
    "clean.state",
    "voice-bgsid",
    "1777999999.123456",
)

FIXTURE_THREAD_TS_GLOBS = (
    "test-loopback-*",
    "pytest-*",
    "test-*",
    "cascade.*",
    "clean.*",
    "thread_*",
    "voice-CAtest_*",
)


def _default_db_path() -> Path:
    """Resolve the prod state.db path the same way the Slack channel does
    (NEO_STATE_DB, else <NEO_DATA>/state.db)."""
    import sys

    root = str(Path(__file__).resolve().parent.parent)
    if root not in sys.path:
        sys.path.insert(0, root)
    from neo.core import paths

    return Path(paths.state_db_path())


def find_orphan_rows(conn: sqlite3.Connection) -> list[tuple]:
    """Return (task_number, thread_ts, summary, slack_task_thread_ts)
    tuples for every fixture-shape row that has nothing real attached.

    Filter is intentionally strict:
      - thread_ts matches the fixture allowlist (exact OR GLOB)
      - summary is NULL or empty (real tasks summarize the work)
      - slack_task_thread_ts is NULL or empty (real tasks open a
        dedicated Slack thread for their output)

    The double-empty gate is what makes this idempotent against legit
    rows that happen to share a prefix — a real task on thread_ts
    ``test-edge-case`` populated its slack_task_thread_ts long ago and
    will not match here.
    """
    placeholders = ",".join("?" * len(EXACT_FIXTURE_THREAD_TS))
    glob_clauses = " OR ".join(["thread_ts GLOB ?"] * len(FIXTURE_THREAD_TS_GLOBS))
    sql = f"""
        SELECT task_number, thread_ts, summary, slack_task_thread_ts
        FROM tasks
        WHERE (thread_ts IN ({placeholders}) OR {glob_clauses})
          AND (summary IS NULL OR summary = '')
          AND (slack_task_thread_ts IS NULL OR slack_task_thread_ts = '')
        ORDER BY task_number ASC
    """
    params = (*EXACT_FIXTURE_THREAD_TS, *FIXTURE_THREAD_TS_GLOBS)
    return conn.execute(sql, params).fetchall()


def delete_orphan_rows(conn: sqlite3.Connection, rows: list[tuple]) -> int:
    if not rows:
        return 0
    task_numbers = [r[0] for r in rows]
    qmarks = ",".join("?" * len(task_numbers))
    cur = conn.execute(
        f"DELETE FROM tasks WHERE task_number IN ({qmarks})",
        task_numbers,
    )
    return cur.rowcount


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument(
        "--apply", action="store_true",
        help="Commit deletes. Without this, prints what would be removed.",
    )
    p.add_argument(
        "--db", type=Path, default=None,
        help="Override the state.db path (default: $NEO_STATE_DB or $NEO_DATA/state.db).",
    )
    args = p.parse_args(argv)

    db_path = args.db or _default_db_path()
    if not db_path.exists():
        print(f"state.db not found at {db_path}", file=sys.stderr)
        return 2

    with sqlite3.connect(db_path) as conn:
        rows = find_orphan_rows(conn)
        print(f"Found {len(rows)} orphan fixture-shape task rows in {db_path}:")
        for r in rows[:50]:
            print(f"  task {r[0]:>5} thread_ts={r[1]!r}")
        if len(rows) > 50:
            print(f"  ... and {len(rows) - 50} more")
        if not args.apply:
            print("\n(dry-run; re-run with --apply to delete)")
            return 0
        deleted = delete_orphan_rows(conn, rows)
        conn.commit()
        print(f"Deleted {deleted} rows.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
