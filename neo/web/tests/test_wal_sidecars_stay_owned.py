"""state.db's -wal / -shm side files stay owned by the database's owner.

SQLite creates the WAL side files as whichever process opens the database
first and deletes them when the last connection closes. Once every
connection closed (store-conn-closes) the root-run web app kept
re-creating them root-owned, and the echo-run services got ``unable to open
database file`` (the Slack bridge, 17:07 and 17:18 UTC). Two guards:
the root process hands root-owned sidecars back to the db's owner at every
close, and the session worker anchors one connection for its lifetime so
the files are created by echo and never deleted.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from neo.core import storage


def _db(tmp_path: Path) -> storage.Store:
    return storage.Store(tmp_path / "state.db")


def test_a_root_process_hands_root_owned_sidecars_to_the_db_owner(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    db.write_bytes(b"")
    (tmp_path / "state.db-wal").write_bytes(b"")
    (tmp_path / "state.db-shm").write_bytes(b"")
    owner = os.stat(db)
    chowned: list[tuple[str, int, int]] = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    # Pretend the sidecars were created by root (uid 0) while the db is ours.
    real_lstat = os.lstat

    class _RootStat:
        st_uid = 0
        st_gid = 0

    monkeypatch.setattr(os, "lstat", lambda p: _RootStat() if str(p).endswith(("-wal", "-shm")) else real_lstat(p))
    monkeypatch.setattr(os, "chown", lambda p, u, g: chowned.append((str(p), u, g)))
    storage._adopt_sidecars(db)
    assert sorted(chowned) == sorted([
        (str(db) + "-wal", owner.st_uid, owner.st_gid),
        (str(db) + "-shm", owner.st_uid, owner.st_gid),
    ])


def test_a_non_root_process_never_tries_to_chown(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    db.write_bytes(b"")
    (tmp_path / "state.db-wal").write_bytes(b"")
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(os, "chown", lambda *a: pytest.fail("chown as non-root"))
    storage._adopt_sidecars(db)


def test_closing_a_store_connection_adopts_the_sidecars(tmp_path, monkeypatch):
    store = _db(tmp_path)
    seen: list[str] = []
    monkeypatch.setattr(storage, "_adopt_sidecars", lambda p: seen.append(str(p)))
    with store._conn() as c:
        c.execute("SELECT 1").fetchone()
    assert seen == [str(store.db_path)]


def test_a_missing_sidecar_is_not_an_error(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    db.write_bytes(b"")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    storage._adopt_sidecars(db)  # no -wal / -shm on disk: nothing to do


def test_the_session_worker_anchors_one_connection_for_its_lifetime(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    from neo.web import session_worker as sw

    store = _db(tmp_path)
    with store._conn() as c:
        c.execute("PRAGMA journal_mode=WAL")
    anchor = sw._anchor_sidecars(store)
    assert anchor is not None
    wal = tmp_path / "state.db-wal"
    # Another connection opening and closing must not delete the side files:
    # the anchor still holds them.
    with store._conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS t (x)")
    assert wal.exists(), "the WAL vanished although the anchor is open"
    assert isinstance(anchor._c, sqlite3.Connection)


def test_the_anchor_is_optional_when_the_store_cannot_be_read(monkeypatch):
    from neo.web import session_worker as sw

    class _Broken:
        def _conn(self):
            raise sqlite3.OperationalError("unable to open database file")

    assert sw._anchor_sidecars(_Broken()) is None


def test_the_build_page_fetches_origin_once_per_window(monkeypatch):
    from neo.web.routes import selfmod

    runs: list[list[str]] = []
    monkeypatch.setattr(selfmod, "_as_owner", lambda argv, env: (argv, env))
    monkeypatch.setattr(selfmod.subprocess, "run", lambda argv, **kw: runs.append(argv))
    selfmod._last_fetch["t"] = 0.0
    monkeypatch.setattr(selfmod, "_FETCH_MEMO_SECS", 15.0)
    assert selfmod._fetch_origin_if_stale() is True
    selfmod._fetch_thread.join(5)     # the fetch runs off the request thread
    assert selfmod._fetch_origin_if_stale() is False
    assert selfmod._fetch_origin_if_stale() is False
    assert len(runs) == 1 and runs[0][:2] == ["git", "fetch"]
    monkeypatch.setattr(selfmod, "_FETCH_MEMO_SECS", 0.0)
    assert selfmod._fetch_origin_if_stale() is True
    selfmod._fetch_thread.join(5)
    assert len(runs) == 2
