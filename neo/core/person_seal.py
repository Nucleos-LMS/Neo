"""Names on the lists of removed people, so that the lists alone tell nothing.

A plain hash of an address can be checked against a guess. So each entry is a
keyed hash, and the key is a file in the credentials folder, never in the
database: ``<key id>:<hmac>``. The key id tells entries made with another key
apart; nobody can say who those are, so the callers treat them as "could be
anybody" and stay closed.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
import sqlite3
from pathlib import Path
from typing import Optional

log = logging.getLogger("neo.person_seal")

KEY_FILENAME = "removed_people.key"
_KEY_RE = re.compile(r"[0-9a-f]{64}\Z")


def _path() -> Path:
    from neo.core.paths import creds_dir
    return creds_dir() / KEY_FILENAME


def _read(p: Path) -> Optional[bytes]:
    """The key; None when there is no file. Raises on a damaged one, which is
    never replaced: somebody may still have the right copy."""
    try:
        text = p.read_text("ascii").strip()
    except FileNotFoundError:
        return None
    if not _KEY_RE.match(text):
        raise ValueError(f"{KEY_FILENAME} is damaged")
    return bytes.fromhex(text)


def _make(p: Path) -> None:
    """Write a new key in one step; a key another process made first stays."""
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = p.with_name(f".{p.name}.{secrets.token_hex(6)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32) + "\n")
            f.flush()
            os.fsync(f.fileno())
            if os.geteuid() == 0:       # the installer: the service must read it
                own = p.parent.stat()
                os.fchown(f.fileno(), own.st_uid, own.st_gid)
        try:
            os.link(tmp, p)
        except FileExistsError:
            pass
    finally:
        os.unlink(tmp)


def key(*, create: bool = False) -> Optional[bytes]:
    """The key, or None (logged) when there is none to be had."""
    try:
        p = _path()
        k = _read(p)
        if k is None and create:
            _make(p)
            k = _read(p)
        return k
    except Exception as e:  # noqa: BLE001 - the callers stay closed without it
        log.error("the key for the list of removed people cannot be used: %s",
                  type(e).__name__)
        return None


def key_to_write(conn) -> Optional[bytes]:
    """The key for new entries, made at the first one. Never while entries made
    with a lost key are there: a second key would leave the server with two
    halves no single key opens. New entries stay plain until it is back."""
    k = key()
    if k is not None:
        return k
    for table in ("removed_members", "removed_slack", "session_cutoffs"):
        try:
            if conn.execute(f"SELECT 1 FROM {table} WHERE instr(who, ':') > 0 LIMIT 1").fetchone():
                log.error("%s is missing: put it back from the backup of the credentials folder",
                          KEY_FILENAME)
                return None
        except sqlite3.OperationalError as e:
            if "no such table" not in str(e):
                raise
    return key(create=True)


def prefix(k: bytes) -> str:
    return hashlib.sha256(b"neo-removed-people-key-id:" + k).hexdigest()[:12] + ":"


def seal(k: Optional[bytes], who: str) -> str:
    """The entry for ``who`` (a ``person_key``). Without a key it is ``who``
    itself: a removal that is written down plainly beats one that is not."""
    if k is None:
        return who
    return prefix(k) + hmac.new(k, who.encode(), hashlib.sha256).hexdigest()


def reseal(conn, table: str, value: str, k: Optional[bytes]) -> int:
    """Turn a table's plain entries into sealed ones; how many there were."""
    if k is None:
        return 0
    rows = conn.execute(
        f"SELECT who, {value} FROM {table} WHERE instr(who, ':') = 0").fetchall()
    for who, v in rows:
        conn.execute(
            f"INSERT INTO {table} (who, {value}) VALUES (?, ?) ON CONFLICT(who) "
            f"DO UPDATE SET {value} = MAX({value}, excluded.{value})", (seal(k, who), v))
        conn.execute(f"DELETE FROM {table} WHERE who = ?", (who,))
    return len(rows)
