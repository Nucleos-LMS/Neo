"""Server-side store for authlib's pending OAuth state.

WHY. With no ``cache``, authlib's Starlette integration keeps every pending
authorize in the COOKIE session: ``_state_<provider>_<state>`` holding the
redirect_uri, a nonce and the whole authorize URL again (~1.3 KB base64 for
Google's 11-scope connect). Next to the multi-account roster that pushed the
302's Set-Cookie past nginx's 4 KB proxy buffer, and the person saw
"502 Bad Gateway" instead of Google (a second user,
"upstream sent too big header").

Given a cache, authlib keeps the data HERE and only an ``{"exp"}`` marker in
the session, and the callback still requires that marker (RFC 6749 §10.12),
so the state stays bound to the browser that started the flow.

SQLite beside state.db, so a restart (every promotion restarts the web unit)
does not strand someone halfway through Google's consent screen. Its own
file, tiny rows, short timeout: it never joins the state.db lock queue. Any
SQLite failure falls back to process memory rather than failing a sign-in.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

_SCHEMA = ("CREATE TABLE IF NOT EXISTS oauth_state ("
           " k TEXT PRIMARY KEY, v TEXT NOT NULL, exp REAL NOT NULL)")


def default_path() -> Path:
    explicit = os.environ.get("NEO_OAUTH_STATE_DB")
    if explicit:
        return Path(explicit)
    state_db = os.environ.get("NEO_STATE_DB")
    if state_db:
        base = Path(state_db).parent
    else:
        from neo.core import paths as _paths
        base = Path(_paths.state_db_path()).parent
    return base / "oauth_state.db"


class OAuthStateCache:
    """The async get/set/delete trio authlib's ``OAuth(cache=...)`` calls."""

    def __init__(self, path: str | os.PathLike | None = None):
        self._path = Path(path) if path else default_path()
        self._mem: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()
        self._ready = False

    def _conn(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self._path), timeout=2)
        if not self._ready:
            con.execute(_SCHEMA)
            try:
                os.chmod(self._path, 0o600)
            except OSError:
                pass
            self._ready = True
        return con

    def _get(self, key: str) -> str | None:
        now = time.time()
        try:
            with self._conn() as con:
                row = con.execute("SELECT v, exp FROM oauth_state WHERE k = ?", (key,)).fetchone()
            if row and row[1] > now:
                return row[0]
        except sqlite3.Error:
            log.warning("oauth_state_cache: sqlite get failed; using memory", exc_info=True)
        with self._lock:
            hit = self._mem.get(key)
        return hit[0] if hit and hit[1] > now else None

    def _set(self, key: str, value: str, expires_in: int | None) -> None:
        now = time.time()
        exp = now + (expires_in or 3600)
        try:
            with self._conn() as con:
                con.execute("INSERT OR REPLACE INTO oauth_state (k, v, exp) VALUES (?, ?, ?)",
                            (key, value, exp))
                con.execute("DELETE FROM oauth_state WHERE exp <= ?", (now,))
            return
        except sqlite3.Error:
            log.warning("oauth_state_cache: sqlite set failed; using memory", exc_info=True)
        with self._lock:
            self._mem = {k: v for k, v in self._mem.items() if v[1] > now}
            self._mem[key] = (value, exp)

    def _delete(self, key: str) -> None:
        try:
            with self._conn() as con:
                con.execute("DELETE FROM oauth_state WHERE k = ?", (key,))
        except sqlite3.Error:
            log.warning("oauth_state_cache: sqlite delete failed", exc_info=True)
        with self._lock:
            self._mem.pop(key, None)

    def _pop(self, key: str) -> str | None:
        """Read and delete in one step: of two callers, one gets the value."""
        now = time.time()
        try:
            with self._conn() as con:
                row = con.execute("DELETE FROM oauth_state WHERE k = ? RETURNING v, exp",
                                  (key,)).fetchall()
            if row:
                return row[0][0] if row[0][1] > now else None
        except sqlite3.Error:
            log.warning("oauth_state_cache: sqlite pop failed; using memory", exc_info=True)
        with self._lock:
            hit = self._mem.pop(key, None)
        return hit[0] if hit and hit[1] > now else None

    # authlib awaits these. The work is one indexed row on a private file, so
    # it runs inline rather than paying a thread hop per sign-in.
    async def get(self, key):
        return self._get(str(key))

    async def set(self, key, value, expires_in=None):
        self._set(str(key), str(value), expires_in)

    async def delete(self, key):
        self._delete(str(key))
