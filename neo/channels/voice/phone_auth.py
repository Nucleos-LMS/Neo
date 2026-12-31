"""Caller → account resolution for the PSTN transport (option 2, slice 1).

ONE THREAD, MANY TRANSPORTS: a phone call becomes an ordinary task owned by
the person who called (neo/web/routes/calls.py). A web call knows its user from
the session cookie; a PSTN call only knows a caller-ID string, so this module
is the ONLY bridge from "a number dialed in" to "an account with privileges".

The model: people REGISTER numbers connected to
their account; a registered + VERIFIED number authenticates as that account
when it calls in. Verification is possession-based (an SMS code to the number,
slice 2) — this slice is the record and the resolution, with the invariants
the transport will rely on:

  * FAIL CLOSED everywhere. Anonymous/withheld caller-ID, a malformed number,
    an unverified row, a row whose account no longer exists — all resolve to
    None, and None means the call gets NO account (the transport rejects or
    treats it as an unauthenticated guest; it never falls back to the primary
    user — a stranger dialing the org's number must not become the owner).
  * ONE number, ONE account. A number already registered to someone else is
    refused, not silently re-pointed; moving a number is an explicit
    unregister by its owner (or a super admin) first.
  * Numbers are stored and compared in one canonical form (E.164), so
    "(413) 555-0100", "4135550100" and "+14135550100" are the same key.

Registration is self-service for one's OWN account; registering a number onto
SOMEONE ELSE'S account is super-admin only (it grants that account's
privileges to whoever holds the phone).
"""
from __future__ import annotations

import os
import re
import sqlite3
from neo.core.db_telemetry import connect as _db_connect  # writer-lock telemetry
import time
from pathlib import Path
from typing import Optional

__all__ = [
    "normalize",
    "register",
    "mark_verified",
    "unregister",
    "resolve_caller",
    "list_numbers",
]

_DIGITS = re.compile(r"\d+")


def _state_db() -> Path:
    from neo.core import paths

    return Path(paths.state_db_path())


def _conn() -> sqlite3.Connection:
    conn = _db_connect(str(_state_db()), timeout=15)
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS user_phones ("
        " number TEXT PRIMARY KEY,"          # canonical E.164
        " email TEXT NOT NULL,"              # the account this number signs in as
        " verified_at INTEGER,"              # NULL until possession is proven
        " created_at INTEGER NOT NULL,"
        " created_by TEXT NOT NULL)"
    )
    return conn


def normalize(number: Optional[str]) -> Optional[str]:
    """Canonical E.164, or None for anything that is not a dialable number.

    US-biased on purpose (the instance's Twilio numbers are US): a bare
    10-digit number gets +1. International numbers must arrive with their
    country code (Twilio's From always does, as +<cc><number>).
    """
    raw = (number or "").strip().lower()
    if not raw or raw in ("anonymous", "restricted", "unknown", "withheld", "+266696687"):
        return None  # +266696687 is Twilio's literal encoding of "anonymous"
    digits = "".join(_DIGITS.findall(raw))
    if not digits:
        return None
    if raw.startswith("+"):
        return "+" + digits if 7 <= len(digits) <= 15 else None
    if len(digits) == 10:
        return "+1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    return None  # too short / ambiguous — never guess an identity key


def _user_exists(conn: sqlite3.Connection, email: str) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM users WHERE lower(email)=lower(?) LIMIT 1", (email,)
        ).fetchone()
        return bool(row)
    except sqlite3.OperationalError:
        return False  # no users table = nothing to authenticate against


def _is_super_admin(conn: sqlite3.Connection, email: str) -> bool:
    try:
        row = conn.execute(
            "SELECT role FROM users WHERE lower(email)=lower(?) LIMIT 1", (email,)
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    return bool(row) and (row[0] or "").strip().lower() in ("super_admin", "owner")


def register(email: str, number: str, actor: str) -> dict:
    """Attach ``number`` to ``email``'s account, unverified.

    ``actor`` is who is asking: a person may register a number onto their OWN
    account; putting one on someone else's account needs a super admin.
    Refuses a number already registered to a different account.
    """
    email = (email or "").strip().lower()
    actor = (actor or "").strip().lower()
    canon = normalize(number)
    if not canon:
        raise ValueError(f"not a dialable number: {number!r}")
    if not email or not actor:
        raise ValueError("email and actor are required")
    with _conn() as conn:
        if not _user_exists(conn, email):
            raise ValueError(f"no account for {email}")
        if actor != email and not _is_super_admin(conn, actor):
            raise PermissionError(
                "registering a number on another account is super-admin only"
            )
        existing = conn.execute(
            "SELECT email FROM user_phones WHERE number=?", (canon,)
        ).fetchone()
        if existing and existing[0].strip().lower() != email:
            raise ValueError(
                f"{canon} is already registered to another account; "
                "its owner (or a super admin) must unregister it first"
            )
        conn.execute(
            "INSERT INTO user_phones (number, email, verified_at, created_at, created_by)"
            " VALUES (?, ?, NULL, ?, ?)"
            " ON CONFLICT(number) DO UPDATE SET created_by=excluded.created_by",
            (canon, email, int(time.time()), actor),
        )
    return {"number": canon, "email": email, "verified": False}


def mark_verified(number: str, actor: str) -> bool:
    """Record that possession of ``number`` was proven (the SMS-code flow of
    slice 2 calls this on a correct code; a super admin may also vouch)."""
    canon = normalize(number)
    actor = (actor or "").strip().lower()
    if not canon or not actor:
        return False
    with _conn() as conn:
        row = conn.execute(
            "SELECT email FROM user_phones WHERE number=?", (canon,)
        ).fetchone()
        if not row:
            return False
        owner = row[0].strip().lower()
        if actor != owner and not _is_super_admin(conn, actor):
            raise PermissionError("only the number's owner or a super admin may verify it")
        conn.execute(
            "UPDATE user_phones SET verified_at=? WHERE number=?",
            (int(time.time()), canon),
        )
    return True


def unregister(number: str, actor: str) -> bool:
    canon = normalize(number)
    actor = (actor or "").strip().lower()
    if not canon or not actor:
        return False
    with _conn() as conn:
        row = conn.execute(
            "SELECT email FROM user_phones WHERE number=?", (canon,)
        ).fetchone()
        if not row:
            return False
        owner = row[0].strip().lower()
        if actor != owner and not _is_super_admin(conn, actor):
            raise PermissionError("only the number's owner or a super admin may remove it")
        conn.execute("DELETE FROM user_phones WHERE number=?", (canon,))
    return True


def resolve_caller(number: Optional[str]) -> Optional[str]:
    """The transport's one question: who is this caller?

    Returns the account email ONLY for a canonical, registered, VERIFIED
    number whose account still exists. Everything else is None — and None
    must never be widened to a default user by the caller.
    """
    canon = normalize(number)
    if not canon:
        return None
    with _conn() as conn:
        row = conn.execute(
            "SELECT email, verified_at FROM user_phones WHERE number=?", (canon,)
        ).fetchone()
        if not row or not row[1]:
            return None
        email = (row[0] or "").strip().lower()
        if not email or not _user_exists(conn, email):
            return None
        return email


def list_numbers(email: str) -> list[dict]:
    email = (email or "").strip().lower()
    if not email:
        return []
    with _conn() as conn:
        rows = conn.execute(
            "SELECT number, verified_at, created_at FROM user_phones"
            " WHERE lower(email)=? ORDER BY created_at",
            (email,),
        ).fetchall()
    return [
        {"number": n, "verified": bool(v), "created_at": c} for (n, v, c) in rows
    ]
