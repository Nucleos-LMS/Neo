"""Shared by the storage tests: a whole fake server in a temp folder."""
import json
import os
import sqlite3
import subprocess
import time
import types
from pathlib import Path

import pytest

from neo.core import paths, storage_clean as sc, storage_settings as ss

GB, DAY = ss.GB, 86400
MB = 1 << 20
Usage = types.SimpleNamespace


def make_box(monkeypatch, tmp_path):
    """Data, threads, job folders and settings of a server that is not this one."""
    data, wss, scratch = tmp_path / "data", tmp_path / "workspaces", tmp_path / "scratch"
    for d in (data, wss, scratch, tmp_path / "apps"):
        d.mkdir()
    db = tmp_path / "s.db"
    for k in list(os.environ):
        if k.startswith(("NEO_STORAGE_", "ECHO_STORAGE_", "NEO_UPLOAD_MIN", "ECHO_UPLOAD_MIN")):
            monkeypatch.delenv(k)
    for k, v in {"NEO_STATE_DB": db, "NEO_DATA": data, "WORKSPACE_BASE": wss,
                 "NEO_SCRATCH_DIR": scratch, "NEO_APPS_ROOT": tmp_path / "apps",
                 "NEO_ENV_FILE": data / "neo.env"}.items():
        monkeypatch.setenv(k, str(v))
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    assert paths.data() == data and paths.workspace_base() == wss
    b = Usage(root=tmp_path, data=data, wss=wss, db=db, scratch=scratch, env=data / "neo.env",
              total=1000 * GB, free=500 * GB, started=[])
    monkeypatch.setattr(ss, "disk", lambda path=None: (b.total, b.total - b.free, b.free))
    monkeypatch.setattr(sc, "spawn", lambda mode, need=0: b.started.append((mode, need)))
    ss.forget()
    return b


def old(path, days):
    t = time.time() - days * DAY
    for r, _ds, fs in os.walk(path, topdown=False):
        for f in fs:
            os.utime(os.path.join(r, f), (t, t), follow_symlinks=False)
        os.utime(r, (t, t))


@pytest.fixture
def box(monkeypatch, tmp_path):
    yield make_box(monkeypatch, tmp_path)
    ss.forget()


@pytest.fixture
def store(box):
    from neo.core.storage import Store
    return Store.system(box.db, reason="test: storage")


@pytest.fixture
def aged(monkeypatch):
    """ctime cannot be set back, so judge age by mtime in these tests."""
    def touch(p, cap=5000, ours=()):
        return max([os.lstat(p).st_mtime] + [os.lstat(os.path.join(r, f)).st_mtime
                                             for r, _d, fs in os.walk(p) for f in fs])
    monkeypatch.setattr(sc, "last_touch", touch)


def save(store, **changes):
    store.set_storage_policy(ss.with_changes(store.get_storage_policy(), changes, ss.disk()[0]))
    ss.forget()
    return ss.policy(fresh=True)


def raw_policy(db, text, fresh=None):
    con = sqlite3.connect(db)
    con.execute("UPDATE org_settings SET storage_policy = ? WHERE id = 1", (text,))
    if fresh is not None:
        con.execute("UPDATE org_settings SET storage_fresh = ? WHERE id = 1", (fresh,))
    con.commit()
    con.close()
    ss.forget()


def git(cwd, *a):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *a], cwd=cwd,
                   check=True, capture_output=True)


def thread(box, store, ts, idle_days, chat="hello"):
    ws = box.wss / ("thread-" + ts)
    ws.mkdir()
    con = sqlite3.connect(box.db)
    cols = {r[1]: r for r in con.execute("PRAGMA table_info(tasks)")}
    n = (con.execute("SELECT MAX(task_number) FROM tasks").fetchone()[0] or 0) + 1
    row = {"task_number": n, "thread_ts": ts, "last_active_at": int(time.time() - idle_days * DAY)}
    for name, r in cols.items():
        if name not in row and r[3] and r[4] is None and not r[5]:
            row[name] = 0 if "INT" in r[2].upper() else "x"
    con.execute(f"INSERT INTO tasks ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                list(row.values()))
    if chat:
        con.execute("INSERT INTO vulcan_thread_messages (task_number, author, source, body, "
                    "created_at) VALUES (?, 'a', 'web', ?, 1)", (n, chat))
    con.commit()
    con.close()
    return ws


def everything(*tops):
    """Every path below, with its content: equal before and after = untouched."""
    return {str(p): os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None
            for t in tops for p in Path(t).rglob("*")}


def lanes(ws, *names, days=3):
    """Finished package folders, each with the list it can be rebuilt from."""
    for d in names:
        (ws / d / "node_modules/a").mkdir(parents=True)
        (ws / d / "node_modules/a/f").write_text("x")
        (ws / d / "package.json").write_text("{}")
    old(ws, days)


def left(ws):
    return {p.parent.name for p in ws.glob("*/node_modules")}


def add_row(db, table, **row):
    con = sqlite3.connect(db)
    for name, r in {r[1]: r for r in con.execute(f"PRAGMA table_info({table})")}.items():
        if name not in row and r[3] and r[4] is None:
            row[name] = 0 if "INT" in r[2].upper() else "x"
    con.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                list(row.values()))
    con.commit()
    con.close()
