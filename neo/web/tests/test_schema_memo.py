"""Schema DDL runs once per process per database file.

A cold Home boot fired 37 /api/org/apps/{slug}/icon requests; each opened
app_ui._conn() several times and every open re-ran CREATE TABLE IF NOT EXISTS,
which queues on state.db's write lock (260-414 ms each), stalling every other
handler 2-5 s. devices._conn() joined the same convoy from desktop heartbeats,
and org_groups._conn() sits on every group-shared can_view / authz check.

Each helper below must run its CREATEs on the first open of a file and none on
later opens, and must bootstrap a REPLACED file again.
"""
from __future__ import annotations

import sqlite3

import pytest

_real_connect = sqlite3.connect


def _statements(fn) -> list[str]:
    """Every SQL statement run by connections opened inside ``fn``."""
    seen: list[str] = []

    def tracing(*a, **k):
        c = _real_connect(*a, **k)
        c.set_trace_callback(seen.append)
        return c

    sqlite3.connect = tracing
    try:
        fn()
    finally:
        sqlite3.connect = _real_connect
    return seen


def _creates(stmts: list[str]) -> list[str]:
    return [s for s in stmts if "CREATE" in s.upper()]


@pytest.fixture
def state_db(tmp_path, monkeypatch):
    from neo.domain import org_apps, app_ui
    from neo.core import devices, org_groups
    db = tmp_path / "state.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.setattr(org_apps, "_db_path", lambda: db)
    monkeypatch.setattr(org_apps, "_schema_ready", set())
    monkeypatch.setattr(app_ui, "_schema_ready", set())
    monkeypatch.setattr(org_groups, "_schema_ready", set())
    monkeypatch.setattr(devices, "_schema_ready", set())
    return db


def _helpers():
    from neo.domain import app_ui
    from neo.core import devices, org_groups
    return {
        "app_ui": (app_ui._conn, "app_ui_files"),
        "org_groups": (org_groups._conn, "org_groups"),
        "devices": (devices._conn, "devices"),
    }


@pytest.mark.parametrize("name", ["app_ui", "org_groups", "devices"])
def test_second_conn_runs_no_create(state_db, name):
    conn_fn, _table = _helpers()[name]
    first = _creates(_statements(lambda: conn_fn().close()))
    again = _creates(_statements(lambda: conn_fn().close()))
    assert first, f"{name}: first open must create its tables"
    assert again == [], f"{name}: later opens must skip the DDL, ran {again}"


@pytest.mark.parametrize("name", ["app_ui", "org_groups", "devices"])
def test_replaced_file_gets_its_schema_again(state_db, name):
    conn_fn, table = _helpers()[name]
    conn_fn().close()
    state_db.unlink()
    for p in state_db.parent.glob(state_db.name + "-*"):
        p.unlink()
    c = conn_fn()
    try:  # a fresh file must get its tables, not a stale memo
        c.execute(f"SELECT * FROM {table}").fetchall()
    finally:
        c.close()
