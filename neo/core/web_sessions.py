"""Which signed-in web sessions have ended.

The web session is a signed cookie. Clearing it in the browser does nothing to
a copy taken earlier, so the server keeps two short lists of what may no
longer be used:

  ``ended_sessions``   one sign-in on one browser, ended by "Sign out"
  ``session_cutoffs``  one person: every sign-in up to a moment, ended by a
                       new password or by an admin removing them

Each identity inside a session carries its own random id and when it signed in; ``neo/web/session_guard.py`` stamps and checks
them. Neither table holds an address: a person is stored as a keyed hash
(neo/core/person_seal.py). Rows are
dropped once every cookie they could match has expired on its own.
"""
from __future__ import annotations

import hashlib
import logging
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Optional

from neo.core import person_seal
from neo.core.db_telemetry import connect as _db_connect

log = logging.getLogger("neo.web_sessions")

# A session cookie lives 14 days from its last signature; twice that leaves
# room for any clock drift.
KEEP_SECS = 28 * 86400

_DDL = (
    "CREATE TABLE IF NOT EXISTS ended_sessions ("
    "sid TEXT PRIMARY KEY, ended_at REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS session_cutoffs ("
    "who TEXT PRIMARY KEY, before REAL NOT NULL)",
)


class SessionsUnreadable(RuntimeError):
    """The lists could not be read, so nobody can be vouched for."""


def new_sid() -> str:
    return secrets.token_urlsafe(9)


def legacy_sid(signed: str, email: str) -> str:
    """A stable id for a session that began before sessions had ids: an exact
    copy of the cookie, and parallel requests carrying it, get the same one."""
    h = hashlib.sha256(f"{signed}\n{email.strip().lower()}".encode()).hexdigest()
    return "L" + h[:16]


def person_key(email: str) -> str:
    return hashlib.sha256(("neo-session:" + email.strip().lower()).encode()).hexdigest()


def _path(store: Any) -> str:
    base = getattr(store, "_base", None) or store
    p = getattr(base, "db_path", None)
    if p:
        return str(p)
    from neo.core.paths import state_db_path
    return str(state_db_path())


# Sids this process has seen end. An ended session never comes back, so a hit
# needs no database, and open sockets are checked against this alone.
_ended: set[str] = set()
_cutoffs: dict[str, float] = {}
_lock = threading.Lock()


class _Reader:
    """One kept-open read connection, because the check runs on every request.
    Call it from a worker thread, never on the event loop."""

    def __init__(self) -> None:
        self.conn: Optional[sqlite3.Connection] = None
        self.key: Any = None
        self.lock = threading.Lock()

    def rows(self, path: str, sids: list[str], whos: list[str], ours: str):
        with self.lock:
            try:
                st = os.stat(path)
                key = (path, st.st_dev, st.st_ino)
                if self.conn is None or key != self.key:
                    self._close()
                    self.conn = sqlite3.connect(
                        Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2,
                        check_same_thread=False, isolation_level=None)
                    self.key = key
                q = lambda n: ",".join("?" * n)  # noqa: E731
                ended = self.conn.execute(
                    f"SELECT sid FROM ended_sessions WHERE sid IN ({q(len(sids))})",
                    sids).fetchall()
                cuts = self.conn.execute(
                    f"SELECT who, before FROM session_cutoffs WHERE who IN ({q(len(whos))}) "
                    "OR (instr(who, ':') > 0 AND substr(who, 1, ?) != ?)",
                    [*whos, len(ours) or 1, ours]).fetchall()
                return ended, cuts
            except (OSError, sqlite3.Error):
                self._close()
                raise

    def _close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass
        self.conn = self.key = None


_reader = _Reader()


def _write(store: Any, fn) -> None:
    c = _db_connect(_path(store), timeout=15)
    try:
        for stmt in _DDL:
            c.execute(stmt)
        fn(c)
        old = time.time() - KEEP_SECS
        c.execute("DELETE FROM ended_sessions WHERE ended_at < ?", (old,))
        c.execute("DELETE FROM session_cutoffs WHERE before < ?", (old,))
        c.commit()
    finally:
        c.close()


def prepare(store: Any) -> None:
    """Create the tables (at start-up) and seal entries an older version wrote."""
    def seal_old(c) -> None:
        c.execute("PRAGMA secure_delete = ON")
        if c.execute("SELECT 1 FROM session_cutoffs WHERE instr(who, ':') = 0 "
                     "LIMIT 1").fetchone():
            person_seal.reseal(c, "session_cutoffs", "before", person_seal.key_to_write(c))
    _write(store, seal_old)


def end(store: Any, sids: Iterable[str]) -> None:
    """End these sign-ins. Raises if it could not be recorded for good; this
    process refuses them from now on either way."""
    want = sorted({s for s in sids if isinstance(s, str) and s})
    if not want:
        return
    with _lock:
        _ended.update(want)
    now = time.time()
    _write(store, lambda c: c.executemany(
        "INSERT OR IGNORE INTO ended_sessions (sid, ended_at) VALUES (?, ?)",
        [(s, now) for s in want]))


def addresses(store: Any, email: str) -> list[str]:
    """This address and the other sign-in addresses of the same account."""
    e = (email or "").strip().lower()
    c = _db_connect(_path(store), timeout=15)
    try:
        rows = c.execute(
            "SELECT lower(alias) FROM user_aliases WHERE lower(canonical) = ? "
            "AND alias LIKE '%@%' AND lower(alias) NOT IN "
            "(SELECT lower(email) FROM users)", (e,)).fetchall()
    except sqlite3.OperationalError as err:
        if "no such table" not in str(err):
            raise
        rows = []
    finally:
        c.close()
    return [e, *(r[0] for r in rows if r[0] != e)]


def end_everywhere(store: Any, emails: Iterable[str]) -> None:
    """End every sign-in these addresses have, on every browser and device."""
    who = sorted({person_key(e) for e in emails if e and e.strip()})
    if not who:
        return
    now = time.time()
    with _lock:
        for w in who:
            _cutoffs[w] = now
    _write(store, lambda c: write_cutoffs(c, who, now))


def write_cutoffs(conn: sqlite3.Connection, who: Iterable[str], now: float) -> None:
    for ddl in _DDL:
        conn.execute(ddl)
    k = person_seal.key_to_write(conn)
    conn.executemany(
        "INSERT INTO session_cutoffs (who, before) VALUES (?, ?) "
        "ON CONFLICT(who) DO UPDATE SET before = MAX(before, excluded.before)",
        [(person_seal.seal(k, w), now) for w in who])


def ended_here(sid: str, email: str, at: float) -> bool:
    """Memory only: did this process see that sign-in end?"""
    return sid in _ended or at <= _cutoffs.get(person_key(email) if _cutoffs else "", -1.0)


def ended(store: Any, idents: list[tuple[str, str, float]]) -> set[str]:
    """Which of ``(sid, email, signed_in_at)`` may no longer be used."""
    out = {sid for sid, email, at in idents if ended_here(sid, email, at)}
    left = [i for i in idents if i[0] not in out]
    if not left:
        return out
    k = person_seal.key()
    ours = person_seal.prefix(k) if k else ""
    who = {sid: (person_key(email), person_seal.seal(k, person_key(email)))
           for sid, email, _ in left}
    try:
        gone, cuts = _reader.rows(_path(store), [i[0] for i in left],
                                  sorted({w for ws in who.values() for w in ws}), ours)
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):  # nothing was ever ended here
            return out
        raise SessionsUnreadable(type(e).__name__) from e
    except (OSError, sqlite3.Error) as e:
        raise SessionsUnreadable(type(e).__name__) from e
    before = dict(cuts)
    # Made with a key this server does not have: it could be anybody's, so
    # everybody signs in once more.
    lost = max((b for w, b in cuts if ":" in w and not (ours and w.startswith(ours))),
               default=-1.0)
    out |= {r[0] for r in gone}
    out |= {sid for sid, _, at in left
            if at <= max(before.get(w, -1.0) for w in who[sid])}
    if out:
        with _lock:
            _ended.update(out)
    # Not remembered: the key may be back a moment later.
    return out | {sid for sid, _, at in left if at <= lost}
