"""How the server's own browser, and Neo's line to a paired computer, reach the network.

A browser opens far more than the address it was given: redirects, frames, scripts,
websockets, and it looks names up by itself. Checking each URL before the browser
looks it up again leaves a gap, so the server's browser gets no network of its own.
Everything goes through a door on this server that judges the address it dials
(neo/core/net_reach.py).

    kw = browser_door.launch(headless=True, args=[...])     # for Playwright's own launch

A computer's own report says where its Chrome is. ``device_ws`` and ``device_get``
connect there under the same rule; Neo's own relay for it (neo/web/cdp_relay.py)
is a loopback address and is used as it is.

Inside a turn neither is needed: the turn's account has the firewall
(tools/turn_firewall.py) in front of everything it starts, and that would also
refuse a door on a port it does not know.
"""
from __future__ import annotations

import base64
import hmac
import secrets
import threading
import urllib.request
from collections import OrderedDict
from typing import Any, Callable
from urllib.parse import urlsplit

from neo.core import net_reach, turn_send
from neo.domain import app_egress_proxy as proxy

LOOPBACK = ("127.0.0.1", "localhost", "::1")
# WebRTC sends UDP around a proxy unless told not to.
ARGS = ("--force-webrtc-ip-handling-policy=disable_non_proxied_udp",)
_MAX_KEPT = 64
_lock = threading.Lock()


# ------------------------------------------------------------ the server's browser

class _Door(proxy._Handler):
    """Any host, for a browser that shows its ticket: programs that may reach nothing but
    this server's loopback (an app's sandbox) must not find a way out here."""

    def _judge(self) -> Callable | None:
        kind, _, given = (self.headers.get("Proxy-Authorization") or "").partition(" ")
        if kind.lower() != "basic":
            return None
        try:
            user, _, word = base64.b64decode(given.strip()).decode().partition(":")
        except ValueError:
            return None
        with _lock:
            want, judge = _TICKETS.get(user, ("", None))
        return judge if want and hmac.compare_digest(want.encode(), word.encode()) else None

    def _ask(self) -> None:
        self._refuse(407, Proxy_Authenticate='Basic realm="neo"')

    def _reach(self, host: str, port: int):
        judge = self._judge()
        if judge is None:
            raise PermissionError
        try:
            return net_reach.connect(host, port, 20, judge=lambda ip, p: judge(host, ip, p))
        except net_reach.Refused:
            return None

    def _pump(self, a, b, **kw) -> bool:
        return proxy._pump(a, b, idle=None, **kw)        # a page's websocket may be quiet for long


_TICKETS: "OrderedDict[str, tuple[str, Callable]]" = OrderedDict()
_door: str = ""


def _public(host: str, ip: str, port: int) -> bool:
    return net_reach.may_dial(ip, port, net_reach.admin_allow())


def launch(judge: Callable[[str, str, int], bool] | None = None, **kw: Any) -> dict[str, Any]:
    """The arguments for ``chromium.launch``. ``judge(host, ip, port)`` replaces the
    ordinary rule; metadata addresses stay shut whatever it says."""
    if turn_send.in_turn():
        return kw
    global _door
    ask = judge or _public
    user, word = secrets.token_hex(8), secrets.token_urlsafe(24)
    with _lock:
        if not _door:
            srv = proxy._Server(("127.0.0.1", 0), type("_BrowserDoor", (_Door,), {"denied": _Forget()}))
            threading.Thread(target=srv.serve_forever, daemon=True, name="browser-door").start()
            _door = f"http://127.0.0.1:{srv.server_address[1]}"
        _TICKETS[user] = (word, lambda h, ip, p: not net_reach.is_metadata(ip) and ask(h, ip, p))
        while len(_TICKETS) > 4096:         # tickets of browsers long gone
            _TICKETS.popitem(last=False)
    # An empty bypass list, so that Playwright also sends loopback addresses here.
    return {**kw, "args": [*(kw.get("args") or []), *ARGS],
            "proxy": {"server": _door, "username": user, "password": word}}


class _Forget(list):
    def append(self, host) -> None:         # one door for the life of the service
        pass


# ------------------------------------------------------------ a paired computer

_ways: "OrderedDict[str, proxy.BridgeRelay]" = OrderedDict()


def _own(url: str) -> bool:
    return (urlsplit(url).hostname or "").lower() in LOOPBACK


def device_ws(ws_url: str | None) -> str:
    """The websocket address to give a browser library, for a computer's Chrome at
    ``ws_url``. Without one there is nothing to connect to: asking the computer's web
    address instead would let its answer name any address."""
    if not ws_url or urlsplit(ws_url).scheme not in ("ws", "wss"):
        raise ConnectionError("the computer's Chrome did not answer")
    if turn_send.in_turn() or _own(ws_url):
        return ws_url
    with _lock:
        way = _ways.get(ws_url)
        if way is None:
            way = _ways[ws_url] = proxy.BridgeRelay(ws_url).__enter__()
            old = _ways.popitem(last=False)[1] if len(_ways) > _MAX_KEPT else None
        else:
            old = None
            _ways.move_to_end(ws_url)
    if old:
        old.__exit__()                      # stops listening; open lines live on
    return way.url


def device_sock(ws_url: str, timeout: float = 10):
    """A connected socket for a websocket library, or None to let it connect by itself."""
    u = urlsplit(ws_url)
    if turn_send.in_turn() or _own(ws_url):
        return None
    return net_reach.connect(u.hostname or "", u.port or (443 if u.scheme == "wss" else 80),
                             timeout, allow=())


class _Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a):
        return None


def device_get(req: urllib.request.Request, timeout: float = 10):
    """Open a page of a computer's Chrome (/json/...). No redirect is followed: Chrome
    sends none, and through Neo's relay the answer is the computer's."""
    if _own(req.full_url):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}), _Stay).open(
            req, timeout=timeout)
    return net_reach.opener(_Stay, allow=()).open(req, timeout=timeout)
