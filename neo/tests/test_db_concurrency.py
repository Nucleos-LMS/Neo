"""WAL + busy timeouts + the worker singleton — the outage class.

Prod went fully down: one neo_worker held a write transaction across slow
work, state.db was in rollback-journal mode (one writer blocks ALL readers,
even mode=ro connections), and each of Parker's re-sends stacked ANOTHER worker
on the same task. /login and every /api endpoint hung 30s+.

Three pins:
  1. a Store-initialized db is in WAL mode — readers proceed during a write
     transaction instead of erroring;
  2. connections carry a real busy_timeout, so residual contention WAITS
     rather than instantly raising "database is locked";
  3. the composer spawn path refuses to stack a second worker on a task that
     already has a live one.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest


from neo.core.storage import Store  # noqa: E402


def test_store_db_is_wal(tmp_path):
    st = Store(tmp_path / "wal.db")
    with st._conn() as c:
        assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_reader_proceeds_while_a_writer_holds_a_transaction(tmp_path):
    """THE outage: in rollback mode this read raises 'database is locked'."""
    st = Store(tmp_path / "wal.db")
    writer = st._conn()
    writer.execute("BEGIN IMMEDIATE")
    writer.execute(
        "INSERT INTO tasks (task_number, thread_ts, session_uuid, user_message,"
        " summary, status, started_at, last_active_at, task_kind)"
        " VALUES (1,'t','s','m','sum','pending',1,1,'dm_claude')")
    try:
        ro = sqlite3.connect(f"file:{tmp_path/'wal.db'}?mode=ro", uri=True)
        ro.execute("PRAGMA busy_timeout=1000")
        # Must not raise, and sees the pre-transaction snapshot.
        assert ro.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
        ro.close()
    finally:
        writer.rollback()
        writer.close()


def test_connections_carry_busy_timeout(tmp_path):
    st = Store(tmp_path / "wal.db")
    with st._conn() as c:
        assert int(c.execute("PRAGMA busy_timeout").fetchone()[0]) >= 15000


def test_sibling_connectors_carry_busy_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "sib.db"))
    import importlib
    from neo.domain import org_apps
    importlib.reload(org_apps)
    c = org_apps._conn()
    try:
        assert int(c.execute("PRAGMA busy_timeout").fetchone()[0]) >= 15000
    finally:
        c.close()
    from neo.core import devices
    importlib.reload(devices)
    c2 = devices._conn()
    try:
        assert int(c2.execute("PRAGMA busy_timeout").fetchone()[0]) >= 15000
    finally:
        c2.close()


def test_spawn_refuses_to_stack_a_second_worker(monkeypatch):
    import neo.web.routes.tasks as vt

    spawned = []
    monkeypatch.setattr(vt, "_COMPOSER_RUN_SYNC", False)
    monkeypatch.setattr(vt, "_live_worker_ages", lambda tn: [120.0])
    # If the guard fails, the function proceeds into subprocess territory —
    # make that unmissable.
    import subprocess
    monkeypatch.setattr(subprocess, "Popen",
                        lambda *a, **k: spawned.append(a) or None)
    vt._spawn_neo_run(app=None, store=None,
                       task={"task_number": 2714}, prompt="again")
    assert spawned == [], "a live worker on the task must suppress the spawn"


def test_spawn_guard_fails_open(monkeypatch):
    """A broken liveness probe must not silence the composer."""
    import neo.web.routes.tasks as vt

    monkeypatch.setattr(vt, "_COMPOSER_RUN_SYNC", True)  # run inline
    ran = []
    monkeypatch.setattr(vt, "_execute_neo_turn",
                        lambda store, task, prompt: ran.append(prompt))
    monkeypatch.setattr(vt, "_live_worker_ages",
                        lambda tn: (_ for _ in ()).throw(RuntimeError("boom")))
    vt._spawn_neo_run(app=None, store=None,
                       task={"task_number": 1}, prompt="hello")
    assert ran == ["hello"]
