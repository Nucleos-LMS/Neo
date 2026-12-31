"""Signed calls between Neo's OWN processes over loopback.

Loopback is not an identity. Every turn running as a turn-pool
account, every app script in the apps sandbox (``IPAddressAllow=
127.0.0.0/8``) and every service app can open ``127.0.0.1:8443`` with no
forwarded headers, so a route that trusts "the peer is local" trusts all of
them. Routes whose caller is a Neo service, not a turn (the Slack process
telling the web app which human tapped a card), therefore also require this
signature.

The key is derived from ``VULCAN_SESSION_SECRET``, which the service units
load from their EnvironmentFile and which is never in a turn's scrubbed
environment, an app sandbox (no env, no repo) or a pool account's reach
(the instance env file is unreadable to the turn group). No secret configured
means nothing can be signed and nothing verifies: fail CLOSED. A per-process
random key would be worse than useless here, because the two processes would
never agree.

Header: ``X-Neo-Internal-Sig: v1.<unix ts>.<hex hmac>`` over
``v1|<ts>|<path>|<sha256(body)>``. The timestamp bounds replay of a captured
header to ``MAX_SKEW_S``; the path and body hash bind it to one request.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import time
from typing import Optional

HEADER = "X-Neo-Internal-Sig"
MAX_SKEW_S = 120
_LABEL = b"neo-internal-auth-v1"


def _key(environ: Optional[dict] = None) -> Optional[bytes]:
    e = os.environ if environ is None else environ
    s = (e.get("VULCAN_SESSION_SECRET") or "").strip()
    if not s:
        return None
    return hmac.new(s.encode("utf-8"), _LABEL, hashlib.sha256).digest()


def _mac(key: bytes, ts: int, path: str, body: bytes) -> str:
    msg = f"v1|{ts}|{path}|{hashlib.sha256(body or b'').hexdigest()}".encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def sign(path: str, body: bytes, *, now: Optional[float] = None,
         environ: Optional[dict] = None) -> str:
    """The header value for a POST of ``body`` to ``path``; '' when unsigned."""
    key = _key(environ)
    if key is None:
        return ""
    ts = int(time.time() if now is None else now)
    return f"v1.{ts}.{_mac(key, ts, path, body)}"


def verify(value: Optional[str], path: str, body: bytes, *,
           now: Optional[float] = None, environ: Optional[dict] = None) -> bool:
    key = _key(environ)
    if key is None or not value:
        return False
    parts = str(value).strip().split(".")
    if len(parts) != 3 or parts[0] != "v1":
        return False
    try:
        ts = int(parts[1])
    except ValueError:
        return False
    t = time.time() if now is None else now
    if abs(t - ts) > MAX_SKEW_S:
        return False
    return hmac.compare_digest(_mac(key, ts, path, body).encode(), parts[2].encode("utf-8", "replace"))
