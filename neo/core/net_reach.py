"""May Neo itself open this address? The one answer for everything it opens for a turn.

A turn reads text other people wrote. If that text takes it over, it can hand Neo an
address: the web address of an app, a sign-in endpoint, a page for the server's own
browser. Neo opens it from its own account, which the turn firewall
(tools/turn_firewall.py) does not cover. So the same rule is applied here:

  * the internet: yes;
  * private and link-local networks, this server itself, and the public IPv6 network it
    is plugged into: only what an administrator lists in NEO_TURN_INNER_ALLOW;
  * the networks an administrator names in NEO_INNER_NETS (an office or a cloud whose own
    computers have public addresses) count as inner too;
  * the cloud's metadata addresses: never, whatever the settings say.

The address the connection goes to is judged, not the name. ``connect`` looks a name up
once, refuses it if ANY answer is an inner address, and dials an answer it has judged,
so a second look-up cannot change it. A redirect is a new connection and is judged
again. The ways to write an IPv4 address inside an IPv6 one count as that address.

    from neo.core import net_reach
    with net_reach.urlopen(req, timeout=20) as r: ...

Use it wherever the host comes from a record, a form, a message or a server's answer.
Standard library only, and nothing of Neo is imported: the egress proxy of a service
app runs with this file and its own, and no other (neo/domain/app_service.py).
The address lists are the firewall's; neo/tests/test_net_reach.py keeps them equal.
"""
from __future__ import annotations

import http.client
import ipaddress
import logging
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("neo.net_reach")

# Azure, Alibaba and Oracle have some of their own.
METADATA4 = ("169.254.0.0/16", "168.63.129.16/32", "100.100.100.200/32", "192.0.0.192/32")
METADATA6 = ("fe80::/10", "fd00:ec2::/32", "fd20:ce::/32", "fd00:c1::/32")
INNER4 = ("0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "172.16.0.0/12",
          "192.0.0.0/24", "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/3")
# With the old ways to write an IPv4 address inside an IPv6 one.
INNER6 = ("::/96", "::ffff:0:0/96", "::ffff:0:0:0/96", "64:ff9b:1::/48", "2001::/32",
          "2002::/16", "fc00::/7", "fec0::/10", "ff00::/8")
NAT64 = ipaddress.ip_network("64:ff9b::/96")
# This server's own public address, for what it serves to everybody.
PUBLIC_PORTS = (80, 443)
# In a host these are read differently by different clients (decoded, or as its end), and
# then it is another host than the one judged.
_ODD = re.compile(r"[%\\/#?@\s]")
_NUMBER = re.compile(r"(?:^|\.)(?:\d+|0x[0-9a-f]*)\.?$", re.I)
# Names that never mean a computer on the internet, whatever a resolver says.
INNER_NAMES = ("localhost", ".localhost", ".local", ".internal", ".lan", ".home.arpa")


def _nets(names):
    return tuple(ipaddress.ip_network(n) for n in names)


_META = _nets(METADATA4 + METADATA6)
_INNER = _nets(INNER4 + INNER6)


class Refused(OSError):
    """Neo does not open this address. Safe to show: it names what was asked for only."""


# ---------------------------------------------------------------- settings

def own_nets6(path: str = "/proc/net/ipv6_route") -> tuple:
    """Public IPv6 networks this server is plugged into (see the firewall's own_nets6)."""
    out = []
    try:
        with open(path, encoding="ascii") as f:
            rows = [x.split() for x in f]
    except OSError:
        return ()
    for w in rows:
        if len(w) < 10 or w[9] == "lo" or int(w[4], 16) or int(w[8], 16) & 0x200:
            continue        # through a router, or a route that refuses
        net = ipaddress.ip_network((int(w[0], 16), int(w[1], 16)), strict=False)
        if 16 <= net.prefixlen < 128 and not any(
                net.version == n.version and net.overlaps(n) for n in _INNER + _META):
            out.append(net)
    return tuple(ipaddress.collapse_addresses(out))


def own_addresses6(path: str = "/proc/net/if_inet6") -> set:
    try:
        with open(path, encoding="ascii") as f:
            return {ipaddress.ip_address(int(x.split()[0], 16)) for x in f if x.strip()}
    except (OSError, ValueError):
        return set()


def inner_nets(text: str) -> tuple:
    """NEO_INNER_NETS -> ([network], [what is wrong]). The same reading as the firewall's."""
    good, bad = [], []
    for item in filter(None, re.split(r"[,\s]+", (text or "").strip())):
        try:
            net = ipaddress.ip_network(item.replace("[", "").replace("]", ""), strict=False)
        except ValueError:
            net = None
        if net is None or net.prefixlen < (8 if net.version == 4 else 16):
            bad.append(f"NEO_INNER_NETS: {item[:60]} is not a network like 203.0.113.0/24. Not used")
        else:
            good.append(net)
    return good, bad


def named_nets() -> tuple:
    """What the administrator named, from this process's own settings."""
    return tuple(inner_nets(os.environ.get("NEO_INNER_NETS", ""))[0])


def parse_allow(text: str, near=()) -> tuple:
    """NEO_TURN_INNER_ALLOW -> ([(network, port or None)], [what is wrong]).
    The same reading as the firewall's."""
    good, bad = [], []
    for item in re.split(r"[,\s]+", text.strip()):
        if not item:
            continue
        m = re.fullmatch(r"\[([0-9a-fA-F:.]+)\](/\d{1,3})?(?::(\d{1,5}))?", item) \
            or re.fullmatch(r"([0-9.]+)(/\d{1,2})?(?::(\d{1,5}))?", item) \
            or re.fullmatch(r"([0-9a-fA-F:.]+)(/\d{1,3})?()", item)
        try:
            net = ipaddress.ip_network(m[1] + (m[2] or ""), strict=False)
            port = int(m[3]) if m[3] else None
        except (TypeError, ValueError):
            bad.append(f"{item[:80]}: not an address")
            continue

        def inside(nets):
            return any(net.version == n.version and net.subnet_of(n) for n in nets)
        if port is not None and not 0 < port < 65536:
            bad.append(f"{item}: no such port")
        elif inside(_META):
            bad.append(f"{item}: a link-local or cloud metadata address is never opened")
        elif not inside(_INNER + tuple(near)):
            bad.append(f"{item}: not an inner network, or larger than one")
        elif port is None and net.overlaps(ipaddress.ip_network(
                "127.0.0.0/8" if net.version == 4 else "::1/128")):
            bad.append(f"{item}: name one port of this server")
        else:
            good.append((net, port))
    return good, bad


def admin_allow() -> list:
    """What the administrator opened, from this process's own settings."""
    text = os.environ.get("NEO_TURN_INNER_ALLOW", "")
    return parse_allow(text, own_nets6() + named_nets())[0] if text.strip() else []


# ---------------------------------------------------------------- the judgement

def _address(ip: str):
    a = ipaddress.ip_address(str(ip).strip("[]").split("%")[0])
    return getattr(a, "ipv4_mapped", None) or a     # the kernel dials that IPv4 address


def _forms(a) -> list:
    """The address and, for a NAT64 one, the IPv4 address the gateway goes to."""
    if a.version == 6 and a in NAT64:
        return [a, ipaddress.ip_address(int(a) & 0xffffffff)]
    return [a]


def _in(a, nets) -> bool:
    return any(a.version == n.version and a in n for n in nets)


def is_metadata(ip: str) -> bool:
    return any(_in(f, _META) for f in _forms(_address(ip)))


def is_inner(ip: str) -> bool:
    """True for every address that is not plainly on the internet. Not an address: True.
    This server's own public address is not one: ``connect`` knows the port and looks."""
    try:
        a = _address(ip)
    except ValueError:
        return True
    named = named_nets()
    return any(_in(f, _META + _INNER + named) or f.is_multicast or not f.is_global
               for f in _forms(a)) or (
                   a.version == 6 and _in(a, own_nets6()) and a not in own_addresses6())


def may_dial(ip: str, port: int | None, allow=()) -> bool:
    """One address and port against the rule. ``allow``: parse_allow()'s list."""
    if not is_inner(ip):
        return True
    try:
        a = _address(ip)
    except ValueError:
        return False
    return not is_metadata(ip) and any(
        a.version == net.version and a in net and p in (None, port) for net, p in allow)


def inner_name(host: str) -> bool:
    h = (host or "").strip("[]").lower().rstrip(".")
    return not h or any(h == n.lstrip(".") or (n[0] == "." and h.endswith(n))
                        for n in INNER_NAMES)


def resolve(host: str, port: int, *, allow=None, judge=None, family: int = 0) -> list[str]:
    """The addresses of ``host``, all of them judged. Refused if one is not allowed: a name
    with an inner and an outer answer is somebody trying it out. OSError if it has none.

    ``judge(ip, port)`` replaces the rule for a caller with settings of its own."""
    allow = admin_allow() if allow is None else allow
    judge = judge or (lambda ip, p: may_dial(ip, p, allow))
    h = (host or "").strip("[]")
    try:
        infos = socket.getaddrinfo(h, port, family, socket.SOCK_STREAM)
    except UnicodeError as e:
        raise OSError(f"not a host name: {h[:80]}") from e
    ips = list(dict.fromkeys(i[4][0] for i in infos))
    if not ips:
        raise OSError(f"{h[:80]} has no address")
    for ip in ips:
        if not judge(ip, port):
            log.warning("not opened: %s port %s is %s", h[:120], port, ip)
            raise Refused(f"{h[:80]} port {port} is on an inner network, which Neo does not "
                          "open. An administrator can allow it with NEO_TURN_INNER_ALLOW")
    return ips


def _odd_number(host: str) -> bool:
    """A host that ends in a number is an address, and unless it is written the one plain
    way (not 010.0.0.1, 127.1 or 0x7f000001) clients read different addresses in it."""
    h = (host or "").strip("[]")
    if not _NUMBER.search(h):
        return False
    try:
        ipaddress.ip_address(h)
        return False
    except ValueError:
        return True


def host_ok(host: str, port: int, *, allow=None) -> bool:
    """A check before something is stored. A name nobody can look up now passes: there is
    nothing to reach, and ``connect`` judges it again."""
    if _ODD.search(host or "") or _odd_number(host):
        return False
    if inner_name(host) and not (allow or (allow is None and admin_allow())):
        return False
    try:
        resolve(host, port, allow=allow)
    except Refused:
        return False
    except OSError:
        return True
    return True


# ---------------------------------------------------------------- the connection

def _is_own(sock) -> bool:
    try:
        return _address(sock.getsockname()[0]) == _address(sock.getpeername()[0])
    except (OSError, ValueError):
        return False


def connect(host: str, port: int, timeout=20, source_address=None, *, allow=None,
            judge=None) -> socket.socket:
    """A TCP connection to a judged address of ``host``."""
    port = int(port)
    allow = admin_allow() if allow is None else allow
    last: OSError | None = None
    for ip in resolve(host, port, allow=allow, judge=judge):
        try:
            s = socket.create_connection((ip, port), timeout, source_address)
        except OSError as e:
            last = e
            continue
        # A public address can still be this server's own.
        if port not in PUBLIC_PORTS and not is_inner(ip) and _is_own(s):
            s.close()
            log.warning("not opened: %s port %s is this server", host[:120], port)
            raise Refused(f"{host[:80]} port {port} is this server itself")
        return s
    raise last or OSError("no address")


# ---------------------------------------------------------------- urllib

def _dialer(req, allow):
    """How urllib connects for this request. With a proxy from the settings the proxy is
    dialled, and the address asked for is judged as far as this server can look it up."""
    if req._tunnel_host or req.has_proxy():
        # The proxy looks the host up, from what urllib sends it: decoded for https, as
        # written for http. Only a plain host means the same in both and here.
        there = req._tunnel_host or re.match(r"[^/]*//([^/?#]*)", req.full_url)[1]
        if _ODD.search(there):
            raise urllib.error.URLError(Refused("not a plain host name, which Neo does not open"))
        u = urllib.parse.urlsplit("//" + there)
        port = u.port or (443 if req._tunnel_host else 80)
        if not host_ok(u.hostname or "", port, allow=allow):
            raise urllib.error.URLError(Refused(
                f"{(u.hostname or '')[:80]} is on an inner network, which Neo does not open"))
        return None
    return lambda addr, timeout=20, source_address=None: connect(
        addr[0], addr[1], timeout, source_address, allow=allow)


def _through(base, dial):
    class Conn(base):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            if dial is not None:
                self._create_connection = dial      # what http.client opens a socket with
    return Conn


class _HTTP(urllib.request.HTTPHandler):
    allow = None

    def http_open(self, req):
        return self.do_open(_through(http.client.HTTPConnection, _dialer(req, self.allow)), req)


class _HTTPS(urllib.request.HTTPSHandler):
    allow = None

    def https_open(self, req):
        return self.do_open(_through(http.client.HTTPSConnection, _dialer(req, self.allow)),
                            req, context=self._context)


def _place(url: str) -> tuple:
    u = urllib.parse.urlsplit(url)
    return u.scheme, u.hostname, u.port or {"http": 80, "https": 443}.get(u.scheme)


class _Redirect(urllib.request.HTTPRedirectHandler):
    """urllib takes every header along, a key too, wherever the answer sends it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and _place(newurl) != _place(req.full_url):
            new.headers = {k: v for k, v in new.headers.items()
                           if k.lower() in ("accept", "accept-language", "user-agent")}
        return new


def opener(*handlers, context=None, allow=None) -> urllib.request.OpenerDirector:
    """An opener for http and https only: file:, ftp: and data: addresses are refused.
    ``handlers`` replace urllib's of the same kind (a stricter redirect handler)."""
    h, s = _HTTP(), _HTTPS(context=context)
    h.allow = s.allow = allow
    given = [x() if isinstance(x, type) else x for x in handlers]
    std = [k() for k in (urllib.request.ProxyHandler, urllib.request.HTTPDefaultErrorHandler,
                         _Redirect, urllib.request.HTTPErrorProcessor,
                         urllib.request.UnknownHandler)
           if not any(isinstance(g, urllib.request.HTTPRedirectHandler if k is _Redirect else k)
                      for g in given)]
    o = urllib.request.OpenerDirector()
    for x in [h, s, *std, *given]:
        o.add_handler(x)
    return o


def urlopen(req, data=None, timeout=20, *, context=None, allow=None):
    """urllib.request.urlopen, for an address somebody else chose."""
    return opener(context=context, allow=allow).open(req, data, timeout)


def requests_session(*, allow=None):
    """A ``requests`` session with the same rule, for a library that takes one."""
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.connection import HTTPConnection, HTTPSConnection
    from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

    def conn(base):
        class Conn(base):
            def _new_conn(self):
                return connect(self._dns_host, self.port or self.default_port, self.timeout,
                               allow=allow)
        return Conn

    def pool(base, cls):
        return type("Pool", (base,), {"ConnectionCls": conn(cls)})

    class Adapter(HTTPAdapter):
        def init_poolmanager(self, *a, **kw):
            super().init_poolmanager(*a, **kw)
            self.poolmanager.pool_classes_by_scheme = {
                "http": pool(HTTPConnectionPool, HTTPConnection),
                "https": pool(HTTPSConnectionPool, HTTPSConnection)}

    s = requests.Session()
    s.trust_env = False             # a proxy from the environment would do the dialling
    for scheme in ("http://", "https://"):
        s.mount(scheme, Adapter())
    return s
