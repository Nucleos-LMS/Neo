"""Response-header budget guard.

nginx reads an upstream's status line + headers into ONE ``proxy_buffer_size``
buffer (default: a 4 KB page). Anything larger is "upstream sent too big
header while reading response header from upstream" and the browser gets a
502 -- the app never sees an error. Once, ``GET /auth/google/connect/
google_personal`` sent 5116 header bytes (a cookie session carrying every
pending OAuth state) and every member's Connect Google died that way.

An earlier change moved the OAuth state server-side. This guard makes the CLASS
impossible on boxes whose nginx config we cannot touch:

* every HTTP response's header bytes are measured (one sum, no parsing);
* above the budget (default 3500, ``NEO_HEADER_BUDGET_BYTES``) it logs a
  WARNING naming the route and the largest headers, so the next growth is
  seen in the journal long before it is a 502;
* while still over budget it DROPS the largest ``Set-Cookie`` that is not the
  session cookie (a lost convenience cookie costs a re-prompt; a 502 costs
  the whole request). The session cookie and ``Location`` are never touched;
  if the session cookie alone is the problem it logs an ERROR instead.

Pure ASGI, wraps only ``http.response.start``: no body buffering.
"""
from __future__ import annotations

import logging
import os

log = logging.getLogger("neo.web.header_budget")

DEFAULT_BUDGET = 3500
# Status line, the Date/Server headers uvicorn appends after us, the blank line.
SERVER_OVERHEAD = 96
SESSION_COOKIE = b"vulcan_session"


def _budget_from_env() -> int:
    try:
        return int(os.environ.get("NEO_HEADER_BUDGET_BYTES") or DEFAULT_BUDGET)
    except ValueError:
        return DEFAULT_BUDGET


def header_bytes(headers) -> int:
    """Wire size of ``name: value\\r\\n`` lines plus the server's own share."""
    return SERVER_OVERHEAD + sum(len(k) + len(v) + 4 for k, v in headers)


def _cookie_name(value: bytes) -> bytes:
    return value.split(b"=", 1)[0].strip()


def trim_headers(headers: list, budget: int,
                 protected_cookies: frozenset[bytes]) -> tuple[list, list[bytes]]:
    """Drop the largest droppable Set-Cookie headers until the response fits.

    Returns ``(headers, dropped_cookie_names)``. Never removes anything but a
    ``set-cookie`` whose cookie name is not in ``protected_cookies``.
    """
    size = header_bytes(headers)
    if size <= budget:
        return headers, []
    candidates = sorted(
        (i for i, (k, v) in enumerate(headers)
         if k.lower() == b"set-cookie" and _cookie_name(v) not in protected_cookies),
        key=lambda i: len(headers[i][1]), reverse=True,
    )
    drop: set[int] = set()
    dropped: list[bytes] = []
    for i in candidates:
        if size <= budget:
            break
        k, v = headers[i]
        drop.add(i)
        dropped.append(_cookie_name(v))
        size -= len(k) + len(v) + 4
    if not drop:
        return headers, []
    return [h for i, h in enumerate(headers) if i not in drop], dropped


def _largest(headers, n: int = 3) -> str:
    top = sorted(headers, key=lambda h: len(h[0]) + len(h[1]), reverse=True)[:n]
    out = []
    for k, v in top:
        name = k.decode("latin-1")
        if k.lower() == b"set-cookie":
            name += "(" + _cookie_name(v).decode("latin-1", "replace")[:40] + ")"
        out.append(f"{name}={len(v)}B")
    return ", ".join(out)


class HeaderBudgetMiddleware:
    """Keep every response's headers under nginx's default proxy buffer."""

    def __init__(self, app, budget: int | None = None,
                 session_cookie: str = "vulcan_session") -> None:
        self.app = app
        self.budget = budget if budget is not None else _budget_from_env()
        self.protected = frozenset({session_cookie.encode("latin-1")})

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)

        budget = self.budget

        async def guarded_send(message):
            if message.get("type") == "http.response.start":
                headers = message.get("headers") or []
                size = header_bytes(headers)
                if size > budget:
                    try:
                        message = self._shrink(scope, message, list(headers), size)
                    except Exception:  # noqa: BLE001 -- never fail a response here
                        log.exception("header budget guard failed; sending as-is")
            await send(message)

        await self.app(scope, receive, guarded_send)

    def _shrink(self, scope, message, headers: list, size: int):
        route = f"{scope.get('method', 'GET')} {scope.get('path', '/')}"
        log.warning(
            "response headers over budget: %s sent %d bytes (budget %d); largest: %s",
            route, size, self.budget, _largest(headers),
        )
        trimmed, dropped = trim_headers(headers, self.budget, self.protected)
        if dropped:
            new_size = header_bytes(trimmed)
            log.warning(
                "header budget: dropped Set-Cookie %s on %s (%d -> %d bytes)",
                ", ".join(d.decode("latin-1", "replace") for d in dropped),
                route, size, new_size,
            )
            message = dict(message)
            message["headers"] = trimmed
            size = new_size
        if size > self.budget:
            log.error(
                "header budget: %s still %d bytes after trimming (budget %d); "
                "nginx's default 4 KB proxy buffer may 502 it. largest: %s",
                route, size, self.budget, _largest(trimmed),
            )
        return message
