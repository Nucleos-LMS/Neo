"""Writer-lock telemetry: who holds state.db's single write lock, for how long.

Neo froze all day behind state.db's writer lock, and nothing could
say who held it — busy_timeout=15s turns every wait into silence. These pin
that the hold and the wait are measured, attributed to the caller (never to
storage.py), carry no values, never break a query, and cost nothing when off.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from neo.core import db_telemetry as t

SECRET = "hunter2-row-value"
ROUTES = Path(__file__).resolve().parents[1] / "routes"
NEO = Path(__file__).resolve().parents[2]


@pytest.fixture
def tl(tmp_path, monkeypatch):
    """Threshold 50ms, JSONL in tmp; returns (db path, jsonl path)."""
    monkeypatch.setattr(t, "THRESHOLD_S", 0.05)
    monkeypatch.setattr(t, "_warned", False)
    jl = tmp_path / "db_lock.jsonl"
    monkeypatch.setenv("NEO_DB_LOCK_LOG_PATH", str(jl))
    db = tmp_path / "state.db"
    c = sqlite3.connect(db)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY, body TEXT)")
    c.commit()
    c.close()
    return db, jl


def _events(jl: Path) -> list[dict]:
    if not jl.exists():
        return []
    return [json.loads(x) for x in jl.read_text().splitlines()]


def test_long_hold_is_logged_with_caller_verb_table_and_no_values(tl, caplog):
    db, jl = tl
    with caplog.at_level(logging.WARNING, logger="neo.db_lock"):
        c = t.connect(db, timeout=15)
        with c:
            c.execute("INSERT INTO tasks (body) VALUES (?)", (SECRET,))
            time.sleep(0.08)
        c.close()
    evs = _events(jl)
    assert len(evs) == 1, evs
    ev = evs[0]
    assert ev["db"] == "state.db"
    assert ev["hold_ms"] >= 70
    assert ev["stmt"] == "INSERT tasks"
    assert ev["end"] == "commit"
    assert ev["caller"].endswith(":test_long_hold_is_logged_with_caller_verb_table_and_no_values")
    assert "test_db_telemetry.py" in ev["caller"]
    assert ev["pid"] > 0 and ev["unit"] and ev["proc"]
    lines = [r.getMessage() for r in caplog.records if r.name == "neo.db_lock"]
    assert len(lines) == 1 and "hold_ms=" in lines[0] and "INSERT tasks" in lines[0]
    assert SECRET not in jl.read_text() and SECRET not in lines[0]


def test_fast_transactions_and_reads_log_nothing(tl):
    db, jl = tl
    c = t.connect(db)
    for i in range(20):
        with c:
            c.execute("INSERT INTO tasks (body) VALUES (?)", (str(i),))
    c.execute("BEGIN")             # deferred: a read txn never takes the lock
    c.execute("SELECT * FROM tasks").fetchall()
    time.sleep(0.08)
    c.commit()
    c.close()
    assert _events(jl) == []


def test_wait_for_the_lock_is_measured(tl):
    db, jl = tl
    held = threading.Event()

    def holder():
        h = t.connect(db, timeout=15)
        h.execute("BEGIN IMMEDIATE")
        held.set()
        time.sleep(0.2)
        h.commit()
        h.close()

    th = threading.Thread(target=holder)
    th.start()
    held.wait(5)
    w = t.connect(db, timeout=15)
    with w:
        w.execute("UPDATE tasks SET body = ? WHERE id = 1", (SECRET,))
    w.close()
    th.join()
    evs = _events(jl)
    waiter = [e for e in evs if e["stmt"] == "UPDATE tasks"]
    holder_ev = [e for e in evs if e["stmt"].startswith("BEGIN")]
    assert waiter and waiter[0]["wait_ms"] >= 100, evs
    assert holder_ev and holder_ev[0]["hold_ms"] >= 150 and holder_ev[0]["caller"].endswith(":holder")
    assert holder_ev[0]["stmt"] == "BEGIN IMMEDIATE"


def test_cursor_rollback_and_close_paths_release(tl):
    db, jl = tl
    c = t.connect(db)
    cur = c.cursor()
    cur.execute("DELETE FROM tasks WHERE id > ?", (0,))
    time.sleep(0.06)
    c.rollback()
    c.execute("UPDATE tasks SET body = 'x'")
    time.sleep(0.06)
    c.close()                       # close() with an open txn rolls it back
    ends = [(e["stmt"], e["end"]) for e in _events(jl)]
    assert ends == [("DELETE tasks", "rollback"), ("UPDATE tasks", "close")]


def test_explicit_commit_statement_releases(tl):
    db, jl = tl
    c = t.connect(db, isolation_level=None)
    c.execute("BEGIN IMMEDIATE")
    time.sleep(0.06)
    c.execute("COMMIT")
    c.close()
    evs = _events(jl)
    assert [(e["stmt"], e["end"]) for e in evs] == [("BEGIN IMMEDIATE", "stmt")]


def test_off_means_plain_sqlite(monkeypatch, tmp_path):
    monkeypatch.setattr(t, "THRESHOLD_S", 0.0)
    assert t.factory() is sqlite3.Connection
    c = t.connect(tmp_path / "x.db")
    assert type(c) is sqlite3.Connection
    c.close()


def test_threshold_setting_parses(monkeypatch):
    monkeypatch.setenv("NEO_DB_LOCK_LOG_MS", "0")
    assert t._read_threshold() == 0.0
    monkeypatch.setenv("NEO_DB_LOCK_LOG_MS", "1000")
    assert t._read_threshold() == 1.0
    monkeypatch.delenv("NEO_DB_LOCK_LOG_MS")
    monkeypatch.delenv("ECHO_DB_LOCK_LOG_MS", raising=False)
    assert t._read_threshold() == 0.25


def test_telemetry_failure_never_breaks_a_query(tl, monkeypatch):
    db, jl = tl

    def boom(*a, **k):
        raise RuntimeError("telemetry exploded")

    monkeypatch.setattr(t, "_caller", boom)
    monkeypatch.setattr(t, "_append_jsonl", boom)
    c = t.connect(db)
    with c:
        c.execute("INSERT INTO tasks (body) VALUES ('a')")
        time.sleep(0.06)
    assert c.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1
    c.execute("INSERT INTO tasks (body) VALUES ('b')")
    time.sleep(0.06)
    c.commit()
    assert c.execute("SELECT count(*) FROM tasks").fetchone()[0] == 2
    c.close()
    assert not jl.exists()


def test_sql_errors_pass_through_untouched(tl):
    db, _ = tl
    c = t.connect(db)
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        c.execute("INSERT INTO nope VALUES (1)")
    c.close()


def test_jsonl_rotates_at_the_cap(tl, monkeypatch):
    db, jl = tl
    monkeypatch.setattr(t, "MAX_BYTES", 600)
    for _ in range(6):
        t._append_jsonl({"ts": time.time(), "pad": "x" * 150})
    assert jl.stat().st_size <= 600
    assert Path(str(jl) + ".1").exists()


def test_store_and_org_apps_connections_are_timed(tl, monkeypatch):
    db, jl = tl
    sdb = db.parent / "store" / "state.db"
    monkeypatch.setenv("NEO_STATE_DB", str(sdb))
    from neo.core.storage import Store
    from neo.domain import org_apps
    s = Store(sdb, _system_context=True)
    with s._conn() as c:
        assert isinstance(c, t.TimedConnection)
        c.execute("CREATE TABLE IF NOT EXISTS wl_probe (body TEXT)")
        c.execute("INSERT INTO wl_probe (body) VALUES ('s')")
        time.sleep(0.06)
    c2 = org_apps._conn()
    try:
        assert isinstance(c2, t.TimedConnection)
    finally:
        c2.close()
    ev = [e for e in _events(jl) if e["stmt"] == "INSERT wl_probe"][-1]
    assert ev["caller"].endswith(":test_store_and_org_apps_connections_are_timed")
    # A write made INSIDE a Store method: `site` is that method in storage.py,
    # `caller` is the innermost frame outside storage.py (this test).
    monkeypatch.setattr(t, "THRESHOLD_S", 1e-9)      # every write is an event
    s.save_session("1.2", "uuid-1", "C1", "U1", 1, owner_email="a@b.c")
    ev = [e for e in _events(jl) if e["stmt"].endswith(" threads")][-1]
    assert "storage.py" in ev["site"] and ev["site"].endswith(":save_session")
    assert ev["caller"].endswith(":test_store_and_org_apps_connections_are_timed")


def test_describe_keeps_verb_and_table_only():
    d = t.describe
    assert d("  INSERT OR REPLACE INTO user_settings (a) VALUES ('x')") == "INSERT user_settings"
    assert d("UPDATE tasks SET body='secret' WHERE id=3") == "UPDATE tasks"
    assert d("delete from turn_timings where ts < 5") == "DELETE turn_timings"
    assert d("-- why\nREPLACE INTO kv VALUES (1)") == "REPLACE kv"
    assert d("CREATE INDEX IF NOT EXISTS ix ON t(a)") == "CREATE ix"
    assert d("BEGIN IMMEDIATE") == "BEGIN IMMEDIATE"
    assert d(None) == "?"
    assert t._takes_lock("SELECT 1") is False
    assert t._takes_lock("BEGIN") is False
    assert t._takes_lock("BEGIN IMMEDIATE") is True


def test_summary_ranks_holders_and_waiters(tmp_path, capsys):
    jl = tmp_path / "e.jsonl"
    now = time.time()
    rows = [
        {"ts": now, "unit": "neo-sessions.service", "caller": "a.py:1:f", "stmt": "INSERT x", "hold_ms": 900, "wait_ms": 0},
        {"ts": now, "unit": "neo-sessions.service", "caller": "a.py:1:f", "stmt": "INSERT x", "hold_ms": 800, "wait_ms": 0},
        {"ts": now, "unit": "neo-web.service", "caller": "b.py:2:g", "stmt": "UPDATE y", "hold_ms": 1200, "wait_ms": 5000},
        {"ts": now - 3 * 86400, "unit": "old", "caller": "c.py:3:h", "stmt": "DELETE z", "hold_ms": 99999, "wait_ms": 0},
    ]
    jl.write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n")
    s = t.summarize(t.load_events(str(jl), t._parse_since("24h")))
    assert s["events"] == 3
    assert s["holders_by_total"][0]["caller"] == "a.py:1:f"       # 1700 total
    assert s["holders_by_max"][0]["caller"] == "b.py:2:g"         # 1200 max
    assert s["waiters_by_total"][0]["caller"] == "b.py:2:g"
    assert t.main(["--summary", "--since", "24h", "--path", str(jl)]) == 0
    out = capsys.readouterr().out
    assert "db_lock events: 3" in out and "neo-web.service" in out and "c.py:3:h" not in out


# --- coverage of the raw writers + sys.path sweep (static: cheap, exact) ----

_RAW_WRITERS = [
    "core/guest_links.py", "core/org_skills.py", "core/devices.py", "core/passwords.py",
    "core/neo_feed.py", "core/identity.py", "core/org_rows.py", "core/org_config.py",
    "core/connections.py", "web/reconcile.py", "web/routes/tasks.py", "web/routes/api.py",
    "domain/access_requests.py", "domain/imessages.py", "domain/org_apps.py",
    "channels/voice/phone_auth.py", "channels/slack/apps.py",
]


@pytest.mark.parametrize("rel", _RAW_WRITERS)
def test_raw_state_db_writers_go_through_telemetry(rel):
    src = (NEO / rel).read_text()
    bare_rw = [ln for ln in src.splitlines()
               if "sqlite3.connect(" in ln and "mode=ro" not in ln
               and not ln.lstrip().startswith(("#", "``", "\"", "'"))]
    assert not bare_rw, f"{rel}: read-write sqlite3.connect bypasses telemetry: {bare_rw}"
    assert "_db_connect(" in src


def test_route_sys_path_inserts_are_idempotent():
    """~30 per-request sys.path.insert calls grew sys.path forever."""
    bad = []
    for f in sorted(ROUTES.glob("*.py")):
        lines = f.read_text().splitlines()
        for i, ln in enumerate(lines):
            m = re.match(r"\s*(_?sys)\.path\.insert\(0, (.+)\)\s*$", ln)
            guard = lines[i - 1].split("#", 1)[0].strip()
            if m and guard != f"if {m.group(2)} not in {m.group(1)}.path:":
                bad.append(f"{f.name}:{i + 1}")
    assert not bad, bad
