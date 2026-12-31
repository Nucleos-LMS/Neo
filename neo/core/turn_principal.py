"""The per-turn principal token: WHO a running turn is, provable by the host.

Previously, a turn's identity reached the loopback endpoints only as a
caller-supplied ``task_number`` behind an "is this localhost" check, and
reached the store only as a sentence in the system prompt ("owner scope is
not optional"). Every turn runs as the same OS user, so a member's turn could
name any task and open any row — a prompt rule, not a permission check. An
unscoped read could cross owners.

Now the host mints a token when it dispatches a turn (``engine._turn_env``)
and hands it to the subprocess as ``NEO_TURN_TOKEN``. The token is an
HMAC-SHA256 over ``task_number|requester|expiry`` under the session secret;
the loopback endpoints and the in-turn store CLI derive the task and the
requester FROM THE TOKEN and refuse a caller that claims otherwise. The model
cannot mint one: the secret never enters the turn's environment.

Honest limit: this is phase 1–2. The turn's subprocess still runs as the
``echo`` user and can open ``state.db`` with ``sqlite3`` from Bash
in defiance of every rule here; only phase 3 (a separate OS user for turns,
with the DB and other workspaces unreadable to it) closes that. Everything
that goes through a documented path is enforced from here on.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time
from contextvars import ContextVar
from typing import Optional

ENV = "NEO_TURN_TOKEN"
HEADER = "X-Neo-Turn-Token"
# Pre-rename names. A turn that started before the rename, or a
# saved skill written against the old name, still reads/sends these, so the
# host mirrors the env var and the loopback endpoints still accept the header.
# Delete both once no session older than the rename is alive.
LEGACY_ENV = "ECHO_TURN_TOKEN"
LEGACY_HEADER = "X-Echo-Turn-Token"
DEFAULT_TTL_SECS = 6 * 3600

_BOOT_SECRET: Optional[bytes] = None


#: True while the service answers a request that carries a turn's or a job's
#: token (set in neo/web/turn_auth.py before any route runs).
_turn_request: ContextVar[bool] = ContextVar("neo_turn_request", default=False)


def mark_turn_request() -> None:
    _turn_request.set(True)


def by_turn() -> bool:
    """Is a turn (or a job it left behind) doing this, and not a person?"""
    return _turn_request.get() or bool((os.environ.get(ENV) or os.environ.get(LEGACY_ENV) or "").strip())


def _secret() -> bytes:
    """The signing key: the session secret, or a per-process random one.

    A random fallback means a box without VULCAN_SESSION_SECRET still mints
    tokens that THIS host process verifies, and nothing else can forge — but
    a token then dies with the process that minted it. Never a constant.
    """
    global _BOOT_SECRET
    s = (os.environ.get("VULCAN_SESSION_SECRET") or "").strip()
    if s:
        return s.encode("utf-8")
    if _BOOT_SECRET is None:
        _BOOT_SECRET = secrets.token_bytes(32)
    return _BOOT_SECRET


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")


def _unb64(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def _sign(payload: str, secret: Optional[bytes] = None) -> str:
    return _b64(hmac.new(secret or _secret(), payload.encode("utf-8"),
                         hashlib.sha256).digest())


def mint(task_number: int, requester: Optional[str], *,
         ttl_secs: int = DEFAULT_TTL_SECS, now: Optional[int] = None,
         secret: Optional[bytes] = None, call_id: str = "") -> str:
    """``v1.<b64 payload>.<b64 sig>`` for this task + requester, expiring.
    ``call_id`` marks the phone line's token for that one call: what it posts
    there are the caller's own words. No turn is ever given one.
    ``secret`` lets the detach runner (cron, outside the service env) re-mint
    under the session secret it read from the service .env itself."""
    tn = int(task_number)
    who = (requester or "").strip().lower()
    if "|" in who:              # it would read as the next field
        raise ValueError("bad requester")
    exp = int(now if now is not None else time.time()) + int(ttl_secs)
    payload = f"{tn}|{who}|{exp}" + (f"|{call_id}" if call_id else "")
    return f"v1.{_b64(payload.encode('utf-8'))}.{_sign(payload, secret)}"


# Why a token was refused. The wire error stays
# ``turn_token_invalid``; these ride next to it as ``reason`` so a refusal
# says WHICH: a token that simply aged out is a renewal problem, a bad
# signature is a different secret (or a forgery), malformed is not a token.
REASON_MISSING = "missing"
REASON_MALFORMED = "malformed"
REASON_BAD_SIGNATURE = "bad_signature"
REASON_EXPIRED = "expired"


def check(token: Optional[str], *, now: Optional[int] = None,
          secret: Optional[bytes] = None,
          allow_expired: bool = False) -> tuple[Optional[dict], str]:
    """``(principal, "")`` or ``(None, reason)``; never raises.

    ``reason`` is one of missing / malformed / bad_signature / expired. The
    signature is checked BEFORE the expiry is read, so "expired" is only ever
    said about a token this host really signed. ``allow_expired`` returns the
    principal of a genuine but expired token (its ``expires_at`` in the past)
    for the one caller that may renew it: the detach runner, for the job the
    token was minted for.
    """
    if not token or not isinstance(token, str) or not token.strip():
        return None, REASON_MISSING
    try:
        version, p64, sig = token.strip().split(".")
        if version != "v1":
            return None, REASON_MALFORMED
        payload = _unb64(p64).decode("utf-8")
    except Exception:  # noqa: BLE001 - a malformed token is simply not one
        return None, REASON_MALFORMED
    try:
        good = hmac.compare_digest(_sign(payload, secret), sig)
    except Exception:  # noqa: BLE001 - e.g. a non-ascii signature
        return None, REASON_MALFORMED
    if not good:
        return None, REASON_BAD_SIGNATURE
    try:
        tn_s, who, exp_s, *call = payload.split("|", 3)
        p = {"task_number": int(tn_s), "requester": who or None, "expires_at": int(exp_s)}
        if call:
            p["call_id"] = call[0]
    except Exception:  # noqa: BLE001
        return None, REASON_MALFORMED
    if p["expires_at"] < int(now if now is not None else time.time()) and not allow_expired:
        return None, REASON_EXPIRED
    return p, ""


def verify(token: Optional[str], *, now: Optional[int] = None,
           secret: Optional[bytes] = None) -> Optional[dict]:
    """``{"task_number", "requester", "expires_at"}`` or None.

    None for anything that is not a token this host signed: wrong shape,
    bad signature, expired (``check`` says which). ``requester`` is None
    when the turn had no resolved requester (primary-user semantics, exactly
    as the env var). ``secret`` lets a process outside the service env (the
    detach runner, started by cron) verify against the session secret it
    read itself.
    """
    return check(token, now=now, secret=secret)[0]


def from_env() -> Optional[dict]:
    """The principal of the turn THIS process runs inside, or None when
    this is not a turn (a daemon, a test, a shell)."""
    return verify(os.environ.get(ENV))
