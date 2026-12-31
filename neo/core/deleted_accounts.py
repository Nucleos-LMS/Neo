"""Accounts their own owner deleted: who may not walk back in, and the record.

Two tables in state.db:

* ``deleted_accounts``  one hash per deleted address. An allowed email domain
  (or the env allow-list) would otherwise let the address sign straight back
  in and quietly rebuild the account. A person with a ``users`` row again
  (an admin or a colleague invited them, or they signed up afresh) is not
  refused, and the hash is dropped.
* ``account_deletions`` one row per deletion: when, and how many of what.
  States: deleting (first pass), settling
  (waiting for the second), sweeping (second pass), done.
  While the clean-up runs it also holds the addresses it still has to clean
  up after; they are wiped when it finishes, so the lasting record says that
  an account was deleted and nothing about whose.
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from typing import Any, Iterable

from neo.core.db_telemetry import connect as _db_connect
from neo.core.web_sessions import _path, person_key

__all__ = ["DDL", "AccountDeleted", "StillBeingDeleted", "prepare", "refused", "forgive", "pending",
           "open_deletions", "update", "history", "FORGIVING"]

DDL = (
    "CREATE TABLE IF NOT EXISTS deleted_accounts ("
    " who TEXT PRIMARY KEY, at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS account_deletions ("
    " id TEXT PRIMARY KEY, who TEXT NOT NULL, state TEXT NOT NULL,"
    " people_json TEXT, counts_json TEXT NOT NULL DEFAULT '{}',"
    " requested_at INTEGER NOT NULL, swept_at INTEGER, finished_at INTEGER,"
    " attempts INTEGER NOT NULL DEFAULT 0)",
)

# How a users row may come (back) into being for a deleted address: somebody
# invited them, or they signed up afresh with a code. A plain sign-in may not.
FORGIVING = ("invite", "signup")


class AccountDeleted(PermissionError):
    """This address's account was deleted; signing in does not recreate it."""


class StillBeingDeleted(AccountDeleted):
    """The clean-up is running: an account made now would be cleaned up too."""


def _conn(store: Any) -> sqlite3.Connection:
    c = _db_connect(_path(store), timeout=15)
    for stmt in DDL:
        c.execute(stmt)
    return c


def prepare(store: Any) -> None:
    c = _conn(store)
    try:
        c.commit()
    finally:
        c.close()


def is_tombstoned(conn: sqlite3.Connection, email: str) -> bool:
    try:
        return conn.execute("SELECT 1 FROM deleted_accounts WHERE who = ?",
                            (person_key(email),)).fetchone() is not None
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):
            return False
        raise


def forgive(conn: sqlite3.Connection, email: str) -> None:
    """Let the address have an account again. Raises ``StillBeingDeleted``
    while its clean-up is running. The delete comes first: it takes the write
    lock, so a clean-up cannot start between the look and the new account."""
    try:
        conn.execute("DELETE FROM deleted_accounts WHERE who = ?", (person_key(email),))
        rows = conn.execute("SELECT people_json FROM account_deletions WHERE state IN "
                            "('deleting', 'sweeping')").fetchall()
        if any(email in json.loads(r[0] or "{}").get("emails", ()) for r in rows):
            raise StillBeingDeleted("account is still being deleted")
    except sqlite3.OperationalError as e:
        if "no such table" not in str(e):
            raise


def refused(store: Any, email: str | None) -> bool:
    """True when this address deleted its account and nobody has invited it
    back. Raises on an unreadable database: the caller must not guess."""
    e = (email or "").strip().lower()
    if not e:
        return False
    c = sqlite3.connect(f"file:{_path(store)}?mode=ro", uri=True, timeout=10)
    try:
        if not is_tombstoned(c, e):
            return False
        return c.execute("SELECT 1 FROM users WHERE email = ?", (e,)).fetchone() is None
    finally:
        c.close()


def pending(store: Any, email: str) -> bool:
    """Is this address's clean-up still running?"""
    e = (email or "").strip().lower()
    return any(e in d["people"]["emails"] for d in open_deletions(store)
               if d["state"] in ("deleting", "sweeping"))


def record(conn: sqlite3.Connection, people: dict, now: int) -> str:
    """The first write of a deletion (inside the caller's transaction)."""
    did = uuid.uuid4().hex
    for e in people["emails"]:
        conn.execute("INSERT OR REPLACE INTO deleted_accounts (who, at) VALUES (?, ?)",
                     (person_key(e), now))
    conn.execute(
        "INSERT INTO account_deletions (id, who, state, people_json, requested_at)"
        " VALUES (?, ?, 'deleting', ?, ?)",
        (did, person_key(people["emails"][0]), json.dumps(people), now))
    return did


def _row(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["people"] = json.loads(d.pop("people_json") or "null") or {"emails": []}
    d["counts"] = json.loads(d.pop("counts_json") or "{}")
    return d


def _rows(store: Any, where: str, args: Iterable = ()) -> list[dict]:
    c = sqlite3.connect(f"file:{_path(store)}?mode=ro", uri=True, timeout=10)
    c.row_factory = sqlite3.Row
    try:
        return [_row(r) for r in c.execute(
            f"SELECT * FROM account_deletions WHERE {where} ORDER BY requested_at",  # noqa: S608 - fixed text
            tuple(args))]
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):
            return []
        raise
    finally:
        c.close()


def open_deletions(store: Any) -> list[dict]:
    return _rows(store, "state != 'done'")


def get(store: Any, did: str) -> dict | None:
    return next(iter(_rows(store, "id = ?", (did,))), None)


def history(store: Any) -> list[dict]:
    return _rows(store, "1 = 1")


def update(store: Any, did: str, **cols: Any) -> None:
    allowed = {"state", "people_json", "counts_json", "swept_at", "finished_at", "attempts"}
    if not cols or not set(cols) <= allowed:
        raise ValueError("unknown column")
    c = _conn(store)
    try:
        c.execute("UPDATE account_deletions SET "  # noqa: S608 - names checked above
                  + ", ".join(f"{k} = ?" for k in cols) + " WHERE id = ?",
                  (*cols.values(), did))
        c.commit()
    finally:
        c.close()


def now() -> int:
    return int(time.time())
