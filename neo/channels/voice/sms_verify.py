"""Possession proof for registered phone numbers (PSTN auth, slices 2-3).

Slice 1 (``phone_auth``) records "this number belongs to this account" but a
row stays POSSESSION-UNPROVEN — and ``resolve_caller`` returns None for it —
until ``verified_at`` is set. This module is the only self-serve way to set
it: deliver a one-time code to the number; whoever reads it back holds the
phone.

DELIVERY CHANNELS (slice 3). A code goes out as a text (``sms``)
or as a voice call that reads the digits (``call``). ``call`` is the default:
a Twilio API read showed every recent text from both account
numbers ``undelivered`` with error 30034 (unregistered A2P 10DLC) — and
Twilio's Messages POST returns 201 regardless, so an SMS-only flow reported
"sent" for codes that never arrived. A call needs no 10DLC registration.
The channel is chosen per request, else org setting ``phone_verify_channel``,
else env ``PHONE_VERIFY_CHANNEL``, else ``call``. BOTH channels draw on ONE
budget — the resend gap and the daily cap are per number, not per channel,
so switching channel is never a way around a throttle.

Invariants (each one has a test, and each guard was mutation-tested):

  * The code is never stored. Only ``sha256(salt || number || code)`` with a
    per-code random salt; comparison is constant-time (hmac.compare_digest).
  * A code lives ``CODE_TTL_SECS`` (10 min). An expired code is dead and its
    row is deleted on first touch.
  * ``MAX_ATTEMPTS`` (5) wrong guesses kill the code. The attempt is
    counted BEFORE the compare, in an IMMEDIATE transaction, so concurrent
    guesses cannot race past the cap.
  * Resend throttle: no new code within ``RESEND_MIN_SECS`` (60 s) of the
    last send for that number, and at most ``MAX_SENDS_PER_DAY`` (5) sends
    per number per rolling 24 h. The send log is a separate table so deleting
    a code (success/expiry/cap) never resets the daily budget.
  * Only the number's owner (or a super admin) may check a code — and the
    permission check happens BEFORE an attempt is consumed, so a stranger
    cannot burn someone else's attempts.
  * Squatting: an UNVERIFIED registration grants nothing, so it must not be
    able to block the real holder forever. If someone else's unverified row
    has no live code, a new start_verification reclaims it (possession —
    proven by the code — is what wins). A VERIFIED row is never reclaimed.

Twilio delivery is isolated in ``_send_sms`` and ``_place_code_call`` so
tests monkeypatch them; tests must never send a real SMS or place a real
call. The code itself never reaches a log.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import sqlite3
import time
from typing import Optional

from neo.channels.voice import phone_auth

__all__ = [
    "start_verification",
    "check_code",
    "Throttled",
    "SendFailed",
    "CODE_TTL_SECS",
    "MAX_ATTEMPTS",
    "RESEND_MIN_SECS",
    "MAX_SENDS_PER_DAY",
    "CHANNELS",
    "default_channel",
    "code_call_twiml",
]

log = logging.getLogger("neo.voice.sms_verify")

CODE_TTL_SECS = 600
MAX_ATTEMPTS = 5
RESEND_MIN_SECS = 60
MAX_SENDS_PER_DAY = 5
_DAY = 86400
CHANNELS = ("call", "sms")


class Throttled(Exception):
    """Too soon / too many sends. ``retry_after`` is seconds until allowed."""

    def __init__(self, message: str, retry_after: int):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class SendFailed(Exception):
    """Twilio refused or is unconfigured; no code is left pending."""


def _send_sms(number: str, body: str) -> bool:
    """The ONE place a real SMS leaves the box. Tests monkeypatch this."""
    from neo.core.approvals import send_sms  # same Twilio REST path as approvals

    return bool(send_sms(number, body))


def default_channel() -> str:
    """Org setting ``phone_verify_channel``, else env PHONE_VERIFY_CHANNEL,
    else ``call``. Anything unrecognised falls through to the next source."""
    try:
        from neo.core import org_config

        v = org_config.get("phone_verify_channel", None)
    except Exception:  # noqa: BLE001 — a settings read never breaks a send
        v = None
    v = (v or "").strip().lower() if isinstance(v, str) else ""
    if v in CHANNELS:
        return v
    v = (os.environ.get("PHONE_VERIFY_CHANNEL") or "").strip().lower()
    return v if v in CHANNELS else "call"


def code_call_twiml(code: str) -> str:
    """Inline TwiML that reads ``code`` slowly, digit by digit, twice.

    Digits are separated by commas (a spoken pause) and the whole read is
    repeated after a pause, so a caller can write it down. Only digits ever
    reach the document — nothing caller-controlled is interpolated.
    """
    digits = "".join(ch for ch in str(code) if ch.isdigit())
    spoken = ", ".join(digits)
    say = f"Your Neo verification code is {spoken}."
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response>"
        '<Pause length="1"/>'
        f"<Say>{say}</Say>"
        '<Pause length="2"/>'
        f"<Say>Again, your code is {spoken}.</Say>"
        '<Pause length="1"/>'
        f"<Say>It expires in {CODE_TTL_SECS // 60} minutes. Goodbye.</Say>"
        "<Hangup/>"
        "</Response>"
    )


def _place_code_call(number: str, code: str, armed_by: str | None = None) -> bool:
    """The ONE place a verification call leaves the box. Tests monkeypatch
    this. The dial itself is ``neo.core.transmit.transmit_twilio_call``
    (G4: one transmit path), armed by the session user who asked for the
    code; inline TwiML — no webhook, no public URL, nothing to re-point.
    True iff Twilio accepted the call."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        # Belt and braces for a test-isolation gap: a test that
        # forgot to patch this seam fails instead of ringing a real phone.
        raise RuntimeError("sms_verify._place_code_call reached under pytest")
    from neo.core.org_config import env_or
    from neo.core.transmit import TransmitRefused, transmit_twilio_call

    sid = os.environ.get("TWILIO_ACCOUNT_SID", "")
    tok = os.environ.get("TWILIO_AUTH_TOKEN", "")
    frm = env_or("voice_from_number", "TWILIO_PHONE_NUMBER")
    if not (sid and tok and frm and number):
        log.warning("sms_verify: missing Twilio creds or from-number for code call")
        return False
    try:
        return bool(transmit_twilio_call(
            armed_by=armed_by, to=number, twiml=code_call_twiml(code),
            account_sid=sid, auth_token=tok, from_number=frm,
            payload_ref="phone_verify_code"))
    except TransmitRefused:
        log.error("sms_verify: code call to %s refused (not host-armed)", number)
        return False
    except Exception as e:  # noqa: BLE001 — never log the request (it holds the code)
        log.warning("sms_verify: code call to %s failed: %s", number, type(e).__name__)
        return False


def _conn() -> sqlite3.Connection:
    conn = phone_auth._conn()  # noqa: SLF001 — same DB, ensures user_phones
    conn.isolation_level = None  # explicit BEGIN IMMEDIATE below
    conn.execute(
        "CREATE TABLE IF NOT EXISTS phone_verify_codes ("
        " number TEXT PRIMARY KEY,"      # canonical E.164
        " email TEXT NOT NULL,"          # account the code would verify for
        " code_hash TEXT NOT NULL,"      # sha256(salt||number||code), hex
        " salt TEXT NOT NULL,"
        " created_at INTEGER NOT NULL,"
        " expires_at INTEGER NOT NULL,"
        " attempts INTEGER NOT NULL DEFAULT 0)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS phone_verify_sends ("
        " number TEXT NOT NULL, sent_at INTEGER NOT NULL)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS phone_verify_sends_num"
        " ON phone_verify_sends(number, sent_at)"
    )
    return conn


def _hash(salt: str, number: str, code: str) -> str:
    return hashlib.sha256(f"{salt}|{number}|{code}".encode()).hexdigest()


def _now() -> int:
    return int(time.time())


def _reclaim_stale_unverified(conn: sqlite3.Connection, canon: str, email: str, now: int) -> None:
    """Drop SOMEONE ELSE's unverified registration of ``canon`` if it has no
    live code — an unproven claim must not block the phone's real holder."""
    row = conn.execute(
        "SELECT email, verified_at FROM user_phones WHERE number=?", (canon,)
    ).fetchone()
    if not row or row[1] or (row[0] or "").strip().lower() == email:
        return
    live = conn.execute(
        "SELECT 1 FROM phone_verify_codes WHERE number=? AND expires_at>?",
        (canon, now),
    ).fetchone()
    if live:
        return
    conn.execute("DELETE FROM user_phones WHERE number=? AND verified_at IS NULL", (canon,))
    conn.execute("DELETE FROM phone_verify_codes WHERE number=?", (canon,))
    log.info("sms_verify: reclaimed stale unverified %s from %s for %s", canon, row[0], email)


def start_verification(email: str, number: str, actor: str,
                       channel: Optional[str] = None) -> dict:
    """Register ``number`` to ``email`` (if needed) and deliver it a code by
    ``channel`` ("call" | "sms"; None = ``default_channel()``).

    Raises ValueError (bad number / bad channel / taken by a verified account
    / no such account), PermissionError (actor may not register for email),
    Throttled, or SendFailed.
    """
    email = (email or "").strip().lower()
    actor = (actor or "").strip().lower()
    canon = phone_auth.normalize(number)
    if not canon:
        raise ValueError(f"not a dialable number: {number!r}")
    if channel in (None, ""):
        channel = default_channel()
    channel = str(channel).strip().lower()
    if channel not in CHANNELS:
        raise ValueError(f"unknown delivery channel: {channel!r}")
    now = _now()

    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT email, verified_at FROM user_phones WHERE number=?", (canon,)
        ).fetchone()
        if existing and existing[1] and (existing[0] or "").strip().lower() == email:
            conn.execute("COMMIT")
            return {"number": canon, "verified": True, "sent": False,
                    "channel": channel}
        if existing and existing[1]:
            conn.execute("ROLLBACK")
            raise ValueError(
                f"{canon} is already registered to another account; "
                "its owner (or a super admin) must unregister it first"
            )
        # Throttle BEFORE anything else changes state.
        last = conn.execute(
            "SELECT MAX(sent_at) FROM phone_verify_sends WHERE number=?", (canon,)
        ).fetchone()[0]
        if last is not None and now - last < RESEND_MIN_SECS:
            conn.execute("ROLLBACK")
            raise Throttled("a code was just sent; wait before asking again",
                            RESEND_MIN_SECS - (now - last))
        day = conn.execute(
            "SELECT COUNT(*), MIN(sent_at) FROM phone_verify_sends"
            " WHERE number=? AND sent_at>?",
            (canon, now - _DAY),
        ).fetchone()
        if day[0] >= MAX_SENDS_PER_DAY:
            conn.execute("ROLLBACK")
            raise Throttled("too many codes sent to this number today",
                            (day[1] + _DAY) - now)
        _reclaim_stale_unverified(conn, canon, email, now)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()
        raise
    conn.close()

    # phone_auth.register enforces account existence, actor permission and
    # one-number-one-account (a VERIFIED owner elsewhere still refuses).
    phone_auth.register(email, canon, actor)

    code = f"{secrets.randbelow(10**6):06d}"
    salt = secrets.token_hex(16)
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO phone_verify_codes"
            " (number, email, code_hash, salt, created_at, expires_at, attempts)"
            " VALUES (?, ?, ?, ?, ?, ?, 0)"
            " ON CONFLICT(number) DO UPDATE SET email=excluded.email,"
            " code_hash=excluded.code_hash, salt=excluded.salt,"
            " created_at=excluded.created_at, expires_at=excluded.expires_at,"
            " attempts=0",
            (canon, email, _hash(salt, canon, code), salt, now, now + CODE_TTL_SECS),
        )
        # A send counts against the budget whether or not Twilio accepts it —
        # otherwise a failing number is an unlimited retry loop.
        conn.execute(
            "INSERT INTO phone_verify_sends (number, sent_at) VALUES (?, ?)", (canon, now)
        )
        conn.execute(
            "DELETE FROM phone_verify_sends WHERE sent_at<?", (now - 2 * _DAY,)
        )
        conn.execute("COMMIT")
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()

    try:
        if channel == "call":
            ok = _place_code_call(canon, code, armed_by=actor)
        else:
            body = (f"Your verification code is {code}. It expires in "
                    f"{CODE_TTL_SECS // 60} minutes. If you didn't ask for this, "
                    "ignore it.")
            ok = _send_sms(canon, body)
    except Exception as e:  # noqa: BLE001 — any delivery error is a failed send
        # Type only: a traceback could carry the code (it is an argument).
        log.warning("sms_verify: %s delivery raised for %s: %s",
                    channel, canon, type(e).__name__)
        ok = False
    if not ok:
        conn = _conn()
        try:
            conn.execute("DELETE FROM phone_verify_codes WHERE number=?", (canon,))
        finally:
            conn.close()
        raise SendFailed("could not place the verification call" if channel == "call"
                         else "could not send the verification text")
    return {"number": canon, "verified": False, "sent": True,
            "expires_in": CODE_TTL_SECS, "channel": channel}


def check_code(number: str, code: str, actor: str) -> dict:
    """Check a code. Returns ``{"ok": True, "number"}`` on success, else
    ``{"ok": False, "reason": no_code|expired|too_many_attempts|wrong_code|
    malformed, ...}``. Raises PermissionError if ``actor`` is neither the
    code's account nor a super admin (no attempt is consumed)."""
    canon = phone_auth.normalize(number)
    actor = (actor or "").strip().lower()
    if not canon or not actor:
        return {"ok": False, "reason": "no_code"}
    digits = "".join(ch for ch in (code or "") if ch.isdigit())
    now = _now()

    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT email, code_hash, salt, expires_at, attempts"
            " FROM phone_verify_codes WHERE number=?",
            (canon,),
        ).fetchone()
        if not row:
            conn.execute("ROLLBACK")
            return {"ok": False, "reason": "no_code"}
        owner, code_hash, salt, expires_at, attempts = row
        owner = (owner or "").strip().lower()
        if actor != owner and not phone_auth._is_super_admin(conn, actor):  # noqa: SLF001
            conn.execute("ROLLBACK")
            raise PermissionError("only the number's owner or a super admin may verify it")
        if now >= expires_at:
            conn.execute("DELETE FROM phone_verify_codes WHERE number=?", (canon,))
            conn.execute("COMMIT")
            return {"ok": False, "reason": "expired"}
        if attempts >= MAX_ATTEMPTS:
            conn.execute("DELETE FROM phone_verify_codes WHERE number=?", (canon,))
            conn.execute("COMMIT")
            return {"ok": False, "reason": "too_many_attempts"}
        if len(digits) != 6:
            conn.execute("ROLLBACK")
            return {"ok": False, "reason": "malformed"}
        attempts += 1
        conn.execute(
            "UPDATE phone_verify_codes SET attempts=? WHERE number=?", (attempts, canon)
        )
        match = hmac.compare_digest(_hash(salt, canon, digits), code_hash)
        if not match:
            if attempts >= MAX_ATTEMPTS:
                conn.execute("DELETE FROM phone_verify_codes WHERE number=?", (canon,))
                conn.execute("COMMIT")
                return {"ok": False, "reason": "too_many_attempts"}
            conn.execute("COMMIT")
            return {"ok": False, "reason": "wrong_code",
                    "attempts_left": MAX_ATTEMPTS - attempts}
        conn.execute("DELETE FROM phone_verify_codes WHERE number=?", (canon,))
        conn.execute("COMMIT")
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()

    # The code row is gone; mark the registration proven. The actor already
    # passed the owner/super check above, so mark as the owner.
    if not phone_auth.mark_verified(canon, owner):
        return {"ok": False, "reason": "no_code"}  # registration vanished meanwhile
    return {"ok": True, "number": canon}


def discard(number: str) -> None:
    """Drop any pending code for ``number`` (e.g. when it is unregistered)."""
    canon = phone_auth.normalize(number)
    if not canon:
        return
    conn = _conn()
    try:
        conn.execute("DELETE FROM phone_verify_codes WHERE number=?", (canon,))
    finally:
        conn.close()


def pending(number: str) -> Optional[dict]:
    """Is there a live code for ``number``? (UI hint; never exposes the hash.)"""
    canon = phone_auth.normalize(number)
    if not canon:
        return None
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT expires_at, attempts FROM phone_verify_codes WHERE number=?", (canon,)
        ).fetchone()
    finally:
        conn.close()
    if not row or row[0] <= _now():
        return None
    return {"expires_at": row[0], "attempts_left": max(0, MAX_ATTEMPTS - row[1])}
