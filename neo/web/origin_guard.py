"""Cross-origin guard for cookie-authenticated writes.

SameSite=lax stops a page on ANOTHER SITE from riding the session cookie,
but every per-app UI host (``<slug>.apps.<neo host>``) is the SAME SITE as
Neo: lax cookies ride its requests. So a state-changing request (any method
but GET/HEAD/OPTIONS), or a browser-session websocket, that carries the
session cookie AND an Origin header must name Neo's own host.

* No Origin header passes: non-browser clients (webhooks, turn tokens on
  loopback, tests) send none, and a browser always sends one on a
  cross-origin write. The cookie is still the gate; this only stops a page
  elsewhere from borrowing it.
* No session cookie passes: nothing to ride (OAuth form_post callbacks,
  Twilio, public forms). Except where a form SIGNS IN: another site could sign
  this browser in as somebody else there, and what the person then connects
  would be kept in that account.
* ``Origin: null`` (a sandboxed frame, an opaque origin) is refused.
* Allowed hosts: the request's own Host / X-Forwarded-Host, the configured
  public host, legacy hosts, and NEO_ALLOWED_ORIGINS (comma list of extra
  origins or hosts, e.g. a dev server).
"""
from __future__ import annotations

import json
import logging
import os
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

SESSION_COOKIE = "vulcan_session"
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_SIGNS_IN = frozenset({"/auth/password/login", "/auth/code/verify"})


def _netloc(raw: str) -> str:
    s = (raw or "").strip().lower()
    if not s:
        return ""
    if "://" not in s:
        s = "//" + s
    try:
        n = urlsplit(s).netloc or ""
    except ValueError:
        return ""
    # "neo.example.org.:8443": the dot before a port makes no other host.
    name, colon, port = n.rpartition(":")
    if colon and (port.isdigit() or not port):
        return name.rstrip(".") + colon + port
    return n.rstrip(".")


def _host_only(netloc: str) -> str:
    return netloc.rsplit(":", 1)[0] if netloc.count(":") == 1 else netloc


def allowed_netlocs(headers) -> set[str]:
    out: set[str] = set()
    for name in ("x-forwarded-host", "host"):
        v = headers.get(name)
        if v:
            n = _netloc(v.split(",")[0])
            if n:
                out.add(n)
    try:
        from neo.core import public_urls
        for h in [public_urls.host(), *public_urls.legacy_hosts()]:
            if h:
                out.add(h)
    except Exception:  # noqa: BLE001 — config unreadable: own Host still works
        pass
    for part in (os.environ.get("NEO_ALLOWED_ORIGINS") or "").split(","):
        n = _netloc(part)
        if n:
            out.add(n)
    return out


def origin_ok(headers) -> bool:
    """True unless ``headers`` carry an Origin for a host that is not Neo."""
    origin = headers.get("origin")
    if origin is None:
        return True
    o = _netloc(origin)
    if not o or o == "null":
        return False
    allowed = allowed_netlocs(headers)
    # A default port may be spelled or not ("neo.example.org:443").
    return o in allowed or _host_only(o) in {_host_only(a) for a in allowed}


def _has_session_cookie(headers) -> bool:
    return f"{SESSION_COOKIE}=" in (headers.get("cookie") or "")


class _Headers:
    """Lower-cased header lookup over a raw ASGI scope."""

    def __init__(self, scope):
        self._h: dict[str, str] = {}
        for k, v in scope.get("headers") or []:
            key = k.decode("latin-1").lower()
            if key not in self._h:
                self._h[key] = v.decode("latin-1")

    def get(self, name, default=None):
        return self._h.get(name.lower(), default)


class OriginGuardMiddleware:
    """Refuse a cookie-carrying cross-origin write (see module doc)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and \
                (scope.get("method") or "GET").upper() not in _READ_METHODS:
            h = _Headers(scope)
            signs_in = (scope.get("path") or "").rstrip("/") in _SIGNS_IN
            if (signs_in or _has_session_cookie(h)) and not origin_ok(h):
                log.warning("origin guard: refused %s %s from Origin %r",
                            scope.get("method"), scope.get("path"), h.get("origin"))
                detail = "This request came from another origin."
                if signs_in:
                    detail += (" If you did sign in at this server's own address, its owner needs to name that"
                               " address in NEO_ALLOWED_ORIGINS, or have the proxy pass on the Host header.")
                body = json.dumps({"error": "cross_origin", "detail": detail}).encode()
                await send({"type": "http.response.start", "status": 403,
                            "headers": [(b"content-type", b"application/json"),
                                        (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)
