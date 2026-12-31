"""Say WHY a request was "not signed in" — one log line per 401.

A phone can be forced to sign in again and again for no visible reason. The server never ends a session early, so the browser must have arrived
without a usable ``vulcan_session`` cookie — but nginx doesn't log cookies and
the 401 is the same for every cause, so there was no way to tell a browser
that DELETED the cookie from one that sent a cookie we could not read.

Pure ASGI, mounted OUTSIDE SessionMiddleware. On a 401 it classifies the raw
cookie the request carried:

  absent        no vulcan_session cookie at all (the browser dropped it)
  bad_signature present but not signed by the current secret
  expired       present, signed, older than max_age
  no_user       present and valid, but the session holds no signed-in user
  undecodable   signed but not JSON
  ended         a good cookie for a session that was signed out

and logs it with the cookie's byte size, whether the login-hint cookie came
along, and a short UA. Never the cookie value.
"""
from __future__ import annotations

import base64
import json
import logging
from http.cookies import SimpleCookie

log = logging.getLogger("neo.web.session_diag")

SESSION_COOKIE = "vulcan_session"
HINT_COOKIE = "neo_login_hint"


def classify(raw: str | None, secret: str, max_age: int) -> str:
    if not raw:
        return "absent"
    from itsdangerous import BadSignature, SignatureExpired, TimestampSigner
    try:
        data = TimestampSigner(str(secret)).unsign(raw.encode(), max_age=max_age)
    except SignatureExpired:
        return "expired"
    except BadSignature:
        return "bad_signature"
    try:
        sess = json.loads(base64.b64decode(data))
    except Exception:  # noqa: BLE001
        return "undecodable"
    return "ok" if isinstance(sess, dict) and sess.get("user") else "no_user"


def _cookies(scope) -> dict[str, str]:
    for k, v in scope.get("headers") or ():
        if k == b"cookie":
            jar = SimpleCookie()
            try:
                jar.load(v.decode("latin-1"))
            except Exception:  # noqa: BLE001
                return {}
            return {n: m.value for n, m in jar.items()}
    return {}


def _header(scope, name: bytes) -> str:
    for k, v in scope.get("headers") or ():
        if k == name:
            return v.decode("latin-1", "replace")
    return ""


def _short_ua(ua: str) -> str:
    for tag in ("iPhone", "iPad", "Android", "Macintosh", "Windows", "Linux"):
        if tag in ua:
            app = "safari" if "Safari" in ua and "Chrome" not in ua and "CriOS" not in ua else "other"
            return f"{tag}/{app}"
    return (ua or "-")[:40]


class SessionDiagMiddleware:
    def __init__(self, app, *, secret: str, max_age: int):
        self.app = app
        self.secret = secret
        self.max_age = max_age

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)

        async def _send(message):
            if message.get("type") == "http.response.start" and message.get("status") == 401:
                try:
                    jar = _cookies(scope)
                    raw = jar.get(SESSION_COOKIE)
                    log.warning(
                        "session_401 reason=%s path=%s cookie_bytes=%d hint=%s ua=%s",
                        ("ended" if scope.get("neo.session_ended")
                         else classify(raw, self.secret, self.max_age)),
                        scope.get("path", ""), len(raw or ""),
                        "yes" if HINT_COOKIE in jar else "no",
                        _short_ua(_header(scope, b"user-agent")),
                    )
                except Exception:  # noqa: BLE001 — diagnostics never break a response
                    pass
            await send(message)

        return await self.app(scope, receive, _send)
