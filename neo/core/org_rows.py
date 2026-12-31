"""Per-org DATA rows that used to be lists in code (decision 1).

Some per-org facts are not a single setting but a short list of records: the
pre-provisioned identities the prompt teaches, a deprecated integration row
still carrying a live token. They live in one table so every deployment
starts with none and an org's own rows arrive from its seed bundle
(``tools/org_seed.py``) or an admin action.

    org_rows(kind TEXT, key TEXT, value TEXT /*json object*/, updated_at, updated_by)
    PRIMARY KEY (kind, key)

Kinds in use (add one by documenting it here):

``provisioned_identity`` -- a Google identity the assistant may act as from
    a token file in ``paths.creds_dir()``. value: {"email", "token_file",
    "flag_file" (null = always on), "scopes" (human note), "label",
    "connection_slug" (optional), "primary" (bool), "order" (int)}.
``integration`` -- an extra ``integrations_registry.Integration`` row (the
    keyword arguments, JSON-able), appended to the static registry at import.

Same contract as org_config: READS NEVER CREATE A DATABASE and never raise
(an isolated turn user / CI gets []); writes create the table.
"""
from __future__ import annotations

import json
import sqlite3
from neo.core.db_telemetry import connect as _db_connect  # writer-lock telemetry
import threading
import time
from pathlib import Path
from typing import Any

KINDS = ("provisioned_identity", "integration")

_DDL = (
    "CREATE TABLE IF NOT EXISTS org_rows ("
    "  kind TEXT NOT NULL,"
    "  key TEXT NOT NULL,"
    "  value TEXT NOT NULL,"
    "  updated_at INTEGER,"
    "  updated_by TEXT,"
    "  PRIMARY KEY (kind, key)"
    ")"
)
_lock = threading.Lock()
_CACHE_TTL = 5.0
_cache: dict[tuple[str, str], tuple[float, list[dict]]] = {}


def _db_path(db: Any = None) -> Path:
    from neo.core import org_config
    return org_config._db_path(db)


def _check_kind(kind: str) -> str:
    if kind not in KINDS:
        raise ValueError(f"unknown org_rows kind {kind!r}")
    return kind


def list_rows(kind: str, *, db: Any = None) -> list[dict]:
    """Every row of ``kind`` as {"key", **value}, ordered by value.order then key."""
    _check_kind(kind)
    path = _db_path(db)
    ck = (str(path), kind)
    hit = _cache.get(ck)
    now = time.monotonic()
    if hit and now - hit[0] < _CACHE_TTL:
        return [dict(r) for r in hit[1]]
    rows: list[dict] = []
    if path.exists():
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
            try:
                for key, value in conn.execute(
                        "SELECT key, value FROM org_rows WHERE kind=?", (kind,)):
                    try:
                        v = json.loads(value)
                    except ValueError:
                        continue
                    if isinstance(v, dict):
                        rows.append({**v, "key": key})
            finally:
                conn.close()
        except sqlite3.Error:
            rows = []
    rows.sort(key=lambda r: (int(r.get("order") or 0), r["key"]))
    _cache[ck] = (now, rows)
    return [dict(r) for r in rows]


def put(kind: str, key: str, value: dict, by: str | None = None, *, db: Any = None) -> dict:
    """Insert or replace one row. ``value`` must be a JSON-able dict."""
    _check_kind(kind)
    if not key or not isinstance(value, dict):
        raise ValueError("org_rows.put needs a key and a dict value")
    blob = json.dumps({k: v for k, v in value.items() if k != "key"}, sort_keys=True)
    path = _db_path(db)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        conn = _db_connect(path, timeout=15)
        try:
            with conn:
                conn.execute(_DDL)
                conn.execute(
                    "INSERT INTO org_rows (kind, key, value, updated_at, updated_by) "
                    "VALUES (?,?,?,?,?) ON CONFLICT(kind, key) DO UPDATE SET "
                    "value=excluded.value, updated_at=excluded.updated_at, "
                    "updated_by=excluded.updated_by",
                    (kind, key, blob, int(time.time()), (by or "").strip().lower() or None))
        finally:
            conn.close()
    clear_cache()
    return {**json.loads(blob), "key": key}


def delete(kind: str, key: str, *, db: Any = None) -> bool:
    _check_kind(kind)
    path = _db_path(db)
    if not path.exists():
        return False
    with _lock:
        conn = _db_connect(path, timeout=15)
        try:
            with conn:
                conn.execute(_DDL)
                cur = conn.execute("DELETE FROM org_rows WHERE kind=? AND key=?", (kind, key))
        finally:
            conn.close()
    clear_cache()
    return cur.rowcount > 0


def clear_cache() -> None:
    _cache.clear()
