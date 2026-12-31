"""Store() must survive losing the check-then-ALTER migration race.

CI: ``sqlite3.OperationalError: duplicate column name:
owner_email`` at Store.__init__ errored test_home_tiles' fixture and refused a
branch that never touched storage. Two openers of one fresh DB both saw the
column missing; the second ALTER lost.
"""
from __future__ import annotations

import sqlite3

import pytest

from neo.core import storage
from neo.core.storage import _IdempotentDDL


def test_a_lost_add_column_race_is_a_noop():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE t (a TEXT, owner_email TEXT)")
    with pytest.raises(sqlite3.OperationalError):          # the raw failure
        c.execute("ALTER TABLE t ADD COLUMN owner_email TEXT")
    _IdempotentDDL(c).execute("ALTER TABLE t ADD COLUMN owner_email TEXT")


def test_other_errors_still_raise():
    c = _IdempotentDDL(sqlite3.connect(":memory:"))
    with pytest.raises(sqlite3.OperationalError):
        c.execute("ALTER TABLE missing ADD COLUMN x TEXT")
    with pytest.raises(sqlite3.OperationalError):
        c.execute("SELECT * FROM missing")


def test_store_init_survives_a_stale_column_snapshot(tmp_path, monkeypatch):
    """The column list Store reads is stale (another opener already added
    owner_email), so its ALTER hits a duplicate. Must not raise.

    Classes are looked up on the MODULE at call time, never bound at import:
    test_card_supersede does ``importlib.reload(storage)``, which rebinds
    Store and _IdempotentDDL to new class objects. A name imported at
    collection would patch the dead class while Store.__init__ resolves the
    live one, and the stale read would never fire (gate refusal)."""
    db = tmp_path / "race.db"
    storage.Store.system(db, reason="migration race test")
    ddl = storage._IdempotentDDL
    orig = ddl.execute
    stale = {"n": 0}

    def stale_execute(self, sql, *a, **k):
        if isinstance(sql, str) and "table_info(threads" in sql.lower().replace(" ", ""):
            stale["n"] += 1
            return orig(self, "SELECT 1 WHERE 0")    # no rows: stale read
        return orig(self, sql, *a, **k)

    monkeypatch.setattr(ddl, "execute", stale_execute)
    storage._reset_schema_memo()  # migration runs once per process per file
    storage.Store.system(db, reason="migration race test")
    assert stale["n"] >= 1, "the stale snapshot was never exercised"
