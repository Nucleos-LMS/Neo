"""Deny-by-default guard for guest-link sessions.

A guest session (``session["guest_link"]`` with no signed-in ``user``) may
reach ONLY the routes in :data:`ALLOWED_PREFIXES` / :data:`ALLOWED_EXACT`.
Everything else under ``/api/``, ``/internal/`` and ``/ws/``, and every
websocket, answers exactly what an anonymous visitor gets: 401
``{"error": "unauthenticated"}``. Answering like "anonymous" (not a distinct
403) keeps the normal SPA behaviour intact: a guest who wanders into the
full app is bounced to sign-in, the same as anyone without an account.

The route handlers already refuse a session with no ``user``; this guard is
the second, independent line, so a future route that forgets its auth check
still cannot be reached from a guest session. Signed-in sessions (``user``
present) and sessions with no guest key pass straight through untouched, so
with the feature off nothing changes.

Must be added BEFORE ``SessionMiddleware`` (Starlette: earlier = inner) so
``scope["session"]`` exists when this runs.
"""
from __future__ import annotations

import json
import re

SESSION_KEY = "guest_link"

ALLOWED_PREFIXES = ("/api/guest/",)
ALLOWED_EXACT = frozenset({"/api/guest", "/api/org/config/public"})
GUARDED_PREFIXES = ("/api/", "/internal/", "/ws/")
GUARDED_EXACT = frozenset({"/api", "/internal", "/ws"})

# A ``?sig=`` attachment link is authorized by its signature alone (the route
# serves it to an anonymous visitor), so a guest gets exactly the anonymous
# answer there too — no more.
_SIGNED_ATTACHMENT = re.compile(r"^/api/tasks/\d+/attachments/[^/]+$")


def is_guest_only(session) -> bool:
    return (isinstance(session, dict) and bool(session.get(SESSION_KEY))
            and not session.get("user"))


def allowed(path: str, query_string: bytes = b"", method: str = "GET") -> bool:
    """True if a guest-only session may reach ``path``."""
    p = path or "/"
    if p in ALLOWED_EXACT or any(p.startswith(x) for x in ALLOWED_PREFIXES):
        return True
    if not (p in GUARDED_EXACT or any(p.startswith(x) for x in GUARDED_PREFIXES)):
        # Pages and static assets: every handler there already requires a
        # signed-in user for anything private.
        return True
    if (method in ("GET", "HEAD") and _SIGNED_ATTACHMENT.match(p)
            and b"sig=" in (query_string or b"")):
        return True
    return False


class GuestLinkGuardMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        typ = scope.get("type")
        if typ not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        session = scope.get("session")
        if not is_guest_only(session):
            await self.app(scope, receive, send)
            return
        if typ == "websocket":
            await send({"type": "websocket.close", "code": 4401})
            return
        if allowed(scope.get("path") or "", scope.get("query_string") or b"",
                   scope.get("method") or "GET"):
            await self.app(scope, receive, send)
            return
        body = json.dumps({"error": "unauthenticated"}).encode()
        await send({"type": "http.response.start", "status": 401,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode()),
                                (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": body})
