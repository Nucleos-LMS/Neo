"""Store() runs its schema migration once per process per database file.

Every fresh Store re-ran
executescript(SCHEMA), the one-shot backfill UPDATEs and the Home-layout
stamps, holding state.db's write lock 270-530ms each time. model_routing's
30s route cache, the promotion gate's super-admin check and a cold Home load
all build fresh Stores, so the lock stalled every other writer.

Also: importing neo.domain.triage must not configure the ROOT logger of the
importing process (neo-web's log lines all gained a "triage |" prefix).
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from neo.core import storage  # noqa: E402

_WRITES = ("CREATE", "ALTER", "INSERT", "UPDATE", "DELETE", "PRAGMA JOURNAL_MODE")


@pytest.fixture
def traced(monkeypatch):
    """Every SQL statement any new sqlite3 connection runs."""
    statements: list[str] = []
    real = sqlite3.connect

    def connect(*a, **k):
        conn = real(*a, **k)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.delenv("VULCAN_MULTI_USER", raising=False)
    return statements


def _writes(statements):
    return [s for s in statements
            if s.strip().upper().startswith(_WRITES)]


def _tables(db: Path) -> set[str]:
    c = sqlite3.connect(db)
    try:
        return {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        c.close()


def test_second_store_on_same_file_runs_no_schema_sql(tmp_path, traced):
    db = tmp_path / "once.db"
    storage.Store.system(db, reason="init-once test")
    assert any("CREATE TABLE" in s.upper() for s in traced), \
        "the first Store must migrate"
    traced.clear()
    storage.Store.system(db, reason="init-once test")
    assert _writes(traced) == [], _writes(traced)[:5]


def test_a_new_file_still_gets_its_schema(tmp_path, traced):
    storage.Store.system(tmp_path / "a.db", reason="init-once test")
    b = tmp_path / "b.db"
    storage.Store.system(b, reason="init-once test")
    assert {"threads", "tasks", "notifications"} <= _tables(b)


def test_a_file_replaced_under_the_same_path_is_migrated_again(tmp_path, traced):
    db = tmp_path / "swap.db"
    storage.Store.system(db, reason="init-once test")
    os.unlink(db)
    storage.Store.system(db, reason="init-once test")
    assert {"threads", "tasks", "notifications"} <= _tables(db)


def test_relative_and_absolute_paths_share_one_memo(tmp_path, traced, monkeypatch):
    db = tmp_path / "rel.db"
    storage.Store.system(db, reason="init-once test")
    monkeypatch.chdir(tmp_path)
    traced.clear()
    storage.Store.system(Path("rel.db"), reason="init-once test")
    assert _writes(traced) == []


def test_seed_primary_user_skips_the_write_when_already_primary(tmp_path, traced):
    db = tmp_path / "seed.db"
    store = storage.Store.system(db, reason="init-once test")
    store.seed_primary_user("primary@example.org")
    traced.clear()
    store.seed_primary_user("primary@example.org")
    assert [s for s in traced if s.strip().upper().startswith("UPDATE")] == []
    with store._conn() as c:
        row = c.execute("SELECT role, is_primary FROM users WHERE email = ?",
                        ("primary@example.org",)).fetchone()
    assert tuple(row) == ("owner", 1)
    # A demoted row is still put back.
    with store._conn() as c:
        c.execute("UPDATE users SET role = 'member', is_primary = 0")
    store.seed_primary_user("primary@example.org")
    with store._conn() as c:
        row = c.execute("SELECT role, is_primary FROM users").fetchone()
    assert tuple(row) == ("owner", 1)


def test_turn_scoped_refusal_is_unchanged(tmp_path, monkeypatch):
    storage.Store.system(tmp_path / "t.db", reason="init-once test")
    monkeypatch.setenv("NEO_TURN_TOKEN", "x")
    with pytest.raises(storage.InTurnUnscopedStore):
        storage.Store(tmp_path / "t.db")


def _clean_env():
    env = {k: v for k, v in os.environ.items()
           if not k.endswith("TURN_TOKEN") and k != "PYTHONPATH"}
    env["PYTHONPATH"] = str(REPO)
    return env


def test_importing_triage_leaves_the_root_logger_alone():
    out = subprocess.run(
        [sys.executable, "-c",
         "import logging, neo.domain.triage; "
         "print(len(logging.getLogger().handlers))"],
        cwd=str(REPO), env=_clean_env(), capture_output=True, text=True,
        timeout=120,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip().splitlines()[-1] == "0"


def test_triage_cli_still_formats_its_log_lines():
    code = (
        "import logging, runpy, sys\n"
        "sys.argv = ['triage', '--help']\n"
        "try:\n"
        "    runpy.run_module('neo.domain.triage', run_name='__main__')\n"
        "except SystemExit:\n"
        "    pass\n"
        "h = logging.getLogger().handlers\n"
        "print('FMT=' + (h[0].formatter._fmt if h else ''))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=str(REPO), env=_clean_env(),
        capture_output=True, text=True, timeout=120,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    assert "FMT=%(asctime)s %(levelname)s triage | %(message)s" in out.stdout
