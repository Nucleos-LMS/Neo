"""Neo does not hand its pages to a browser that asks for them early.

A web page can have the browser fetch or build another page beforehand
(speculation rules, ``<link rel=prefetch>``). Such a page then comes up without
a new request. The browser broker holds back a script's tab at that request, so
a page of Neo fetched early could come up on a tab a script drives. The browser
marks these fetches itself (``Sec-Purpose``; older ones ``Purpose`` or
``X-Moz``), and no page can take the mark away. Refused, the browser drops the
fetch and asks again in the ordinary way when the page is really opened, so a
person only loses the head start. Neo's own pages ask for none.

``Vary`` keeps a copy a browser stored from an ordinary visit from answering an
early fetch. App hosts are left alone: what an app fetches of its own is its
business. nginx does the same for the files it serves itself (deploy/nginx,
neo/install)."""
from __future__ import annotations

NAMES = (b"sec-purpose", b"purpose", b"x-purpose", b"x-moz")


def is_early(headers) -> bool:
    """``headers``: the raw pairs of an ASGI request."""
    return any(k.lower() in NAMES and (b"prefetch" in v.lower() or b"prerender" in v.lower())
               for k, v in headers)


class EarlyLoadGuardMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") not in ("GET", "HEAD"):
            return await self.app(scope, receive, send)
        from .routes.app_ui import slug_from_host
        host = next((v for k, v in scope["headers"] if k.lower() == b"host"), b"").decode("latin-1")
        if slug_from_host(host.rsplit(":", 1)[0]) is not None:
            return await self.app(scope, receive, send)
        if is_early(scope["headers"]):
            await send({"type": "http.response.start", "status": 503, "headers": [
                (b"cache-control", b"no-store"), (b"vary", b"Sec-Purpose"),
                (b"content-length", b"0")]})
            await send({"type": "http.response.body", "body": b""})
            return

        async def vary(msg):
            if msg["type"] == "http.response.start":
                msg = {**msg, "headers": [*msg.get("headers", ()), (b"vary", b"Sec-Purpose")]}
            await send(msg)
        await self.app(scope, receive, vary)
