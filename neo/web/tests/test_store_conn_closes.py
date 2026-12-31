"""Store connections close when their block ends (outage).

Python 3.12 frees an unclosed sqlite3 connection only on a cyclic GC pass,
so `with store._conn() as c:` without a close left every connection's
database/WAL/shm handles open. The web app (~650 connections per task-list
call) reached its 1024-handle soft limit ten minutes after each start and
wedged with "unable to open database file".
"""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


def _fds() -> int:
    return len(os.listdir("/proc/self/fd"))


def test_with_block_closes_the_connection_without_waiting_for_gc(tmp_path):
    from neo.core.storage import Store

    store = Store(tmp_path / "s.db")
    with store._conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS probe (x INTEGER)")
        c.execute("INSERT INTO probe VALUES (1)")
    base = _fds()
    held = []
    for _ in range(200):
        with store._conn() as c:
            held.append(c.execute("SELECT x FROM probe").fetchone()[0])
    assert _fds() - base <= 2, (
        f"{_fds() - base} handles still open after 200 closed blocks"
    )
    assert held and all(v == 1 for v in held)


def test_an_error_inside_the_block_rolls_back_and_still_closes(tmp_path):
    from neo.core.storage import Store

    store = Store(tmp_path / "s.db")
    with store._conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS probe (x INTEGER)")
    base = _fds()
    try:
        with store._conn() as c:
            c.execute("INSERT INTO probe VALUES (7)")
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert _fds() - base <= 2
    with store._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM probe").fetchone()[0] == 0, "rolled back"


def test_the_bare_form_still_behaves_like_a_connection(tmp_path):
    from neo.core.storage import Store

    store = Store(tmp_path / "s.db")
    conn = store._conn()
    assert conn.execute("SELECT 1").fetchone() == (1,)
    assert isinstance(conn.__enter__(), sqlite3.Connection)
    conn.close()
