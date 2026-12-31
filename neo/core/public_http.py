"""A GET or POST to an address a PERSON typed, public internet only.

The server sits inside a network the person may not be able to reach
themselves, so an address they give Neo must never lead there. The name is
resolved once, every answer must be public, and the connection goes to exactly
that answer: a name that changes its mind between the check and the call gets
nowhere. A redirect may stay on the same host only.
"""
from __future__ import annotations

import http.client
import ipaddress
import socket
import urllib.error
import urllib.parse
import urllib.request

from neo.core import net_reach

MAX_ANSWER = 4 * 1024 * 1024


class NotPublic(OSError):
    """The address leads inside the server's own network, or nowhere."""


def is_public_ip(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    if getattr(a, "ipv4_mapped", None):
        a = a.ipv4_mapped
    if getattr(a, "sixtofour", None):
        return is_public_ip(str(a.sixtofour))
    if a in ipaddress.ip_network("64:ff9b::/96"):
        return is_public_ip(str(ipaddress.ip_address(int(a) & 0xFFFFFFFF)))
    return bool(a.is_global) and not a.is_multicast


def _resolve(host: str, port: int) -> list[str]:
    """Separate so tests can say what a name leads to."""
    return [i[4][0] for i in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


def checked_addresses(host: str, port: int = 443) -> list[str]:
    try:
        found = _resolve(host, port)
    except (OSError, UnicodeError) as e:
        raise NotPublic(f"{host} was not found") from e
    if not found or not all(is_public_ip(ip) and not net_reach.is_inner(ip)
                            for ip in found):
        raise NotPublic(f"{host} is not a public address")
    return found


class _Pinned(http.client.HTTPSConnection):
    def connect(self):
        if self._tunnel_host:
            raise NotPublic("no proxy for a typed address")
        last: OSError | None = None
        for ip in checked_addresses(self.host, self.port):
            try:
                self.sock = socket.create_connection((ip, self.port), self.timeout)
                break
            except OSError as e:
                last = e
        else:
            raise last or NotPublic(f"{self.host} did not answer")
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


class _Handler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_Pinned, req, context=self._context)


class _SameHost(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        a, b = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if req.get_method() in ("GET", "HEAD") and (a.scheme, a.netloc) == (b.scheme, b.netloc):
            return super().redirect_request(req, fp, code, msg, headers, newurl)
        return None


def open_same_host(req: urllib.request.Request, *, timeout: float = 20):
    """urlopen for a call that carries a key: a redirect to another host is not
    followed (it comes back as the HTTPError it is). An address on an inner
    network is refused (net_reach)."""
    return net_reach.opener(_SameHost()).open(req, timeout=timeout)


def request(method: str, url: str, headers: dict[str, str], body: bytes | None = None,
            *, timeout: float = 20) -> tuple[int, bytes]:
    """(status, body). OSError when the address is refused or does not answer."""
    if urllib.parse.urlsplit(url).scheme != "https":
        raise NotPublic("the address must start with https://")
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    # No ProxyHandler: a proxy would do its own, unchecked, name lookup.
    opener = urllib.request.OpenerDirector()
    import ssl
    for h in (_Handler(context=ssl.create_default_context()), _SameHost(),
              urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor()):
        opener.add_handler(h)
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.getcode(), r.read(MAX_ANSWER + 1)
    except urllib.error.HTTPError as e:
        return e.code, e.read(MAX_ANSWER + 1)
