"""Email + password sign-in for an instance with no identity provider.

Neo distribution contract: a fresh instance must be usable with password only
(``auth_password_enabled``), with Google/Microsoft as org-setting toggles over
the org's OWN OAuth client. This module is the credential half; the routes are
``neo/web/routes/password_auth.py``.

Storage: its own table ``user_passwords`` in the instance DB (never a column on
``users`` — that row is shared with OAuth identities and its shape is relied on
by ~40 call sites). One row per canonical email.

Hashing: argon2id when ``argon2-cffi`` is importable, else bcrypt, else the
stdlib ``hashlib.scrypt`` (no new dependency — none of the three is installed
on the current boxes). Every hash is self-describing (``scheme$params$...``),
so a later install that gains argon2 still verifies older scrypt hashes and
re-hashes on the next successful sign-in.

Rate limiting: in-process sliding window, per email AND per client address, so
neither one account nor one source can grind a password. A sign-in that is
refused for rate reasons never touches the hash (no timing oracle on the
limited path), and an unknown email still pays a dummy hash so "no such user"
and "wrong password" cost the same.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import sqlite3
from neo.core.db_telemetry import connect as _db_connect  # writer-lock telemetry
import threading
import time
from collections import deque
from pathlib import Path

MIN_LENGTH = 10
MAX_LENGTH = 1024           # scrypt over megabytes is a cheap DoS

# scrypt parameters: n=2**15, r=8, p=1 -> 32 MiB, ~50-100ms. maxmem must
# cover 128*n*r*p bytes plus slack or hashlib refuses.
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2 ** 15, 8, 1
_SCRYPT_MAXMEM = 64 * 1024 * 1024

SCHEMA = """
CREATE TABLE IF NOT EXISTS user_passwords (
    email       TEXT PRIMARY KEY,      -- canonical lowercased users.email
    hash        TEXT NOT NULL,         -- self-describing scheme$...
    must_change INTEGER NOT NULL DEFAULT 0,
    updated_at  INTEGER NOT NULL,
    updated_by  TEXT
);
"""


class PasswordError(ValueError):
    """A password that fails policy (too short / too long)."""


# --------------------------------------------------------------------------
# hashing


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def _unb64(s: str) -> bytes:
    return base64.b64decode(s.encode("ascii"))


def _preferred_scheme() -> str:
    try:
        import argon2  # noqa: F401
        return "argon2"
    except Exception:  # noqa: BLE001
        pass
    try:
        import bcrypt  # noqa: F401
        return "bcrypt"
    except Exception:  # noqa: BLE001
        pass
    return "scrypt"


def check_policy(password: str) -> None:
    if not isinstance(password, str):
        raise PasswordError("password must be a string")
    if len(password) < MIN_LENGTH:
        raise PasswordError(f"password must be at least {MIN_LENGTH} characters")
    if len(password) > MAX_LENGTH:
        raise PasswordError("password is too long")


def hash_password(password: str, *, scheme: str | None = None) -> str:
    check_policy(password)
    scheme = scheme or _preferred_scheme()
    if scheme == "argon2":
        from argon2 import PasswordHasher
        return "argon2$" + PasswordHasher().hash(password)
    if scheme == "bcrypt":
        import bcrypt
        # bcrypt truncates at 72 bytes; pre-hash so long passphrases count.
        pre = base64.b64encode(hashlib.sha256(password.encode()).digest())
        return "bcrypt$" + bcrypt.hashpw(pre, bcrypt.gensalt()).decode()
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=_SCRYPT_N,
                        r=_SCRYPT_R, p=_SCRYPT_P, maxmem=_SCRYPT_MAXMEM, dklen=32)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64(salt)}${_b64(dk)}"


def verify_hash(password: str, stored: str) -> bool:
    """Constant-time verify against any supported scheme. Never raises."""
    if not isinstance(password, str) or not stored or len(password) > MAX_LENGTH:
        return False
    try:
        scheme, rest = stored.split("$", 1)
        if scheme == "scrypt":
            n, r, p, salt, want = rest.split("$")
            dk = hashlib.scrypt(password.encode("utf-8"), salt=_unb64(salt),
                                n=int(n), r=int(r), p=int(p),
                                maxmem=_SCRYPT_MAXMEM, dklen=len(_unb64(want)))
            return hmac.compare_digest(dk, _unb64(want))
        if scheme == "argon2":
            from argon2 import PasswordHasher
            try:
                return bool(PasswordHasher().verify(rest, password))
            except Exception:  # noqa: BLE001 — VerifyMismatchError & co
                return False
        if scheme == "bcrypt":
            import bcrypt
            pre = base64.b64encode(hashlib.sha256(password.encode()).digest())
            return bool(bcrypt.checkpw(pre, rest.encode()))
    except Exception:  # noqa: BLE001 — malformed hash = no match
        return False
    return False


def needs_rehash(stored: str) -> bool:
    return not (stored or "").startswith(_preferred_scheme() + "$")


_DUMMY_HASH: str | None = None


def _burn_dummy(password: str) -> None:
    """Spend the same work as a real verify (unknown-email path)."""
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password(secrets.token_urlsafe(16))
    verify_hash(password if isinstance(password, str) else "", _DUMMY_HASH)


def generate_password() -> str:
    """A temporary password an admin hands over (~128 bits, URL-safe)."""
    return secrets.token_urlsafe(16)


# --------------------------------------------------------------------------
# storage


def _path(db) -> Path:
    from neo.core import org_config
    return org_config._db_path(db)


def _connect(db) -> sqlite3.Connection:
    c = _db_connect(str(_path(db)), timeout=10)
    c.executescript(SCHEMA)
    return c


def _norm(email: str) -> str:
    return (email or "").strip().lower()


def set_password(email: str, password: str, *, by: str | None = None,
                 must_change: bool = False, db=None) -> None:
    e = _norm(email)
    if not e or "@" not in e:
        raise PasswordError("a valid email is required")
    h = hash_password(password)
    with _connect(db) as c:
        c.execute(
            "INSERT INTO user_passwords (email, hash, must_change, updated_at, updated_by)"
            " VALUES (?, ?, ?, ?, ?) ON CONFLICT(email) DO UPDATE SET"
            " hash=excluded.hash, must_change=excluded.must_change,"
            " updated_at=excluded.updated_at, updated_by=excluded.updated_by",
            (e, h, 1 if must_change else 0, int(time.time()), by),
        )


def clear_password(email: str, *, db=None) -> bool:
    with _connect(db) as c:
        return c.execute("DELETE FROM user_passwords WHERE email = ?",
                         (_norm(email),)).rowcount > 0


def has_password(email: str, *, db=None) -> bool:
    try:
        with _connect(db) as c:
            return c.execute("SELECT 1 FROM user_passwords WHERE email = ?",
                             (_norm(email),)).fetchone() is not None
    except sqlite3.Error:
        return False


def must_change(email: str, *, db=None) -> bool:
    try:
        with _connect(db) as c:
            row = c.execute("SELECT must_change FROM user_passwords WHERE email = ?",
                            (_norm(email),)).fetchone()
        return bool(row and row[0])
    except sqlite3.Error:
        return False


def verify(email: str, password: str, *, db=None) -> bool:
    """True iff ``email`` is a MEMBER (users row) with a matching password.

    Removing someone from the org (users row deleted) disables their password
    even if the user_passwords row is left behind."""
    e = _norm(email)
    try:
        with _connect(db) as c:
            row = c.execute(
                "SELECT p.hash FROM user_passwords p JOIN users u"
                " ON lower(u.email) = p.email WHERE p.email = ?", (e,),
            ).fetchone()
    except sqlite3.Error:
        row = None
    if not row:
        _burn_dummy(password)
        return False
    ok = verify_hash(password, row[0])
    if ok and needs_rehash(row[0]):
        try:
            with _connect(db) as c:
                c.execute("UPDATE user_passwords SET hash = ? WHERE email = ?",
                          (hash_password(password), e))
        except Exception:  # noqa: BLE001 — upgrade is best-effort
            pass
    return ok


# --------------------------------------------------------------------------
# rate limiting


class RateLimiter:
    """Sliding-window failure counter keyed by arbitrary strings.

    ``blocked(keys)`` is True while ANY key has ``limit`` failures inside
    ``window`` seconds. Successful sign-in clears the email key only (the
    address key keeps counting, so one valid account can't launder a spray)."""

    def __init__(self, limit: int = 5, window: float = 15 * 60):
        self.limit, self.window = limit, window
        self._hits: dict[str, deque] = {}
        self._lock = threading.Lock()

    def _trim(self, key: str, now: float) -> deque:
        q = self._hits.setdefault(key, deque())
        while q and now - q[0] > self.window:
            q.popleft()
        return q

    def blocked(self, *keys: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        with self._lock:
            return any(len(self._trim(k, now)) >= self.limit for k in keys if k)

    def retry_after(self, *keys: str, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        with self._lock:
            waits = [self.window - (now - self._trim(k, now)[0])
                     for k in keys if k and len(self._trim(k, now)) >= self.limit]
        return max(1, int(max(waits))) if waits else 0

    def fail(self, *keys: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            for k in keys:
                if k:
                    self._trim(k, now).append(now)
            if len(self._hits) > 10000:      # bound memory under a spray
                for k in [k for k, q in self._hits.items() if not q]:
                    del self._hits[k]

    def clear(self, *keys: str) -> None:
        with self._lock:
            for k in keys:
                self._hits.pop(k, None)

    def clear_prefix(self, prefix: str) -> None:
        """Drop every key starting with ``prefix`` (e.g. all addresses'
        buckets for one email after the owner proves the mailbox)."""
        with self._lock:
            for k in [k for k in self._hits if k.startswith(prefix)]:
                del self._hits[k]


def login_key(email: str, addr: str) -> str:
    """Per-(email, address) failure bucket. A per-email-only
    key let ANYONE hold a user's password login in 429 by spraying wrong
    guesses from anywhere; scoped to the caller's address, a stranger only
    locks themselves out. The per-address limiter still caps a spray."""
    return f"e:{email}|a:{addr}"


def clear_login_lock(email: str) -> None:
    """Lift the sign-in lockout for ``email`` from every address."""
    EMAIL_LIMITER.clear_prefix(f"e:{email}|")
    EMAIL_LIMITER.clear(f"e:{email}")


# One per process: per-email 5 failures / 15 min, per-address 20 / 15 min.
EMAIL_LIMITER = RateLimiter(limit=5, window=15 * 60)
ADDR_LIMITER = RateLimiter(limit=20, window=15 * 60)
