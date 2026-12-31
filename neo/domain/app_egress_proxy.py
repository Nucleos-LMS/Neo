"""A forward proxy that only speaks to an app's own domains.

The sandbox an app script runs in has IPAddressDeny=any except loopback, so
the ONLY way out is this proxy (Chromium's --proxy-server and HTTP(S)_PROXY
both point at it). It allows CONNECT/GET to hosts whose registrable domain is
on the app's list — derived from the record (login_url, warm_url,
api_base_url) plus, when a run drives a paired device, that device's tunnel
host. Everything else is a 403 the script can see in its log. No DNS happens
inside the sandbox: hostnames travel to us.

Stdlib and neo/core/net_reach.py only; one thread per connection; bounded by the
run's lifetime.
"""
from __future__ import annotations

import os
import re
import select
import socket
import ssl
import threading
import time
from email import errors as mail_errors
from fnmatch import fnmatchcase
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import urlsplit

try:
    from neo.core import net_reach
except ImportError:                 # a service app's sidecar: this file and that one, alone
    try:
        import net_reach
    except ImportError:             # its unit was written before net_reach.py existed
        net_reach = None


def _env_get(name, default=None, environ=None):
    """NEO_<x> first, legacy ECHO_<x> second (stdlib copy of neo.core.config.env_get)."""
    e = os.environ if environ is None else environ
    b = name[4:] if name.startswith("NEO_") else name[5:] if name.startswith("ECHO_") else name
    return e["NEO_" + b] if "NEO_" + b in e else e.get("ECHO_" + b, default)


def registrable(host: str) -> str:
    host = (host or "").split(":")[0].strip().lower().rstrip(".")
    parts = host.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def looked_up(host: str) -> str:
    """The name the lookup will really ask for (a soft hyphen or a wide letter
    is folded away there); "" when it would refuse this one."""
    try:
        return host.encode("idna").decode("ascii").strip().lower().rstrip(".")
    except UnicodeError:
        return ""


def _neos(name: str) -> bool:
    """Neo's own host or another app's UI origin."""
    try:
        from neo.domain.org_apps import is_neo_host  # noqa: WPS433
    except ImportError:             # a service app's sidecar: see _Handler.never
        return False
    try:
        return is_neo_host(name)
    except Exception:  # noqa: BLE001 - Neo's own names are not known: it may be one
        return True


def allowed(host: str, domains: set[str]) -> bool:
    h = (host or "").split(":")[0].strip().lower()
    if not h:
        return False
    if not (h in domains or registrable(h) in domains):
        return False
    h = looked_up(h)
    if not h:
        return False
    # A record saved before validation refused it must still
    # not reach Neo's own host or another app's UI origin.
    return not _neos(h)


def _is_public(ip: str) -> bool:
    if net_reach:
        return not net_reach.is_inner(ip)
    # Until the app's unit is written again: the older, narrower check.
    import ipaddress
    try:
        a = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    a = getattr(a, "ipv4_mapped", None) or a
    return bool(a.is_global) and not a.is_multicast


def resolve_public(host: str, port: int) -> tuple[str, int] | None:
    """The address to dial for ``host``, or None when it must not be dialled.

    The allow-list is a list of NAMES, but the proxy runs on the host, outside
    the sandbox's IPAddressDeny. A name the app owner controls (or any
    wildcard-DNS service: ``169.254.169.254.nip.io``) can point at the cloud
    metadata service, the VPC, or loopback, and the proxy would carry the
    script there. So EVERY resolved address must be
    public, and we dial the address we checked, not the name again, so a
    second lookup cannot rebind it. An app that needs a private network has
    its own approved way there (app_private_net), so NEO_TURN_INNER_ALLOW
    opens nothing here.
    """
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return None
    addrs = [i[4][0] for i in infos]
    if not addrs or not all(_is_public(a) for a in addrs):
        return None
    # One spelling per address: ::ffff:93.184.216.34 IS 93.184.216.34.
    import ipaddress
    a = ipaddress.ip_address(addrs[0].split("%")[0])
    return str(getattr(a, "ipv4_mapped", None) or a), port


def _dial(host: str, port: int, refuse=None) -> socket.socket | None:
    """A connection to a public address of ``host``; None when it must not be
    dialled (``refuse`` says so of its address). OSError when nobody answers."""
    dest = resolve_public(host, port)
    if dest is None or (refuse and refuse(dest[0])):
        return None
    if not net_reach:
        return socket.create_connection(dest, timeout=20)
    try:
        return net_reach.connect(*dest, 20, allow=())
    except net_reach.Refused:       # this server's own public address
        return None


_DIGITS = re.compile(r"[0-9]{1,18}")
# Python reads headers as those of a mail and misses the parts of a file upload: they
# come after the headers. That says nothing about how the headers were written.
_UPLOAD = (mail_errors.StartBoundaryNotFoundDefect, mail_errors.NoBoundaryInMultipartDefect,
           mail_errors.MultipartInvariantViolationDefect)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # Filled in per proxy by EgressProxy, on a subclass of its own: two runs at
    # once must not share an allow-list.
    domains: frozenset[str] = frozenset()
    # Neo's own names, for a service app's sidecar: this file is mounted alone
    # there and cannot ask org_apps.
    never: frozenset[str] = frozenset()
    denied: list[str]

    def log_message(self, *a):  # quiet
        pass

    def _length(self) -> int | None:
        """The bytes that belong to this request; None when that is not clear."""
        given = self.headers.get_all("Content-Length") or ["0"]
        unclear = [d for d in self.headers.defects if not isinstance(d, _UPLOAD)]
        if unclear or "Transfer-Encoding" in self.headers or len(given) > 1 or not _DIGITS.fullmatch(given[0].strip()):
            return None
        return int(given[0])

    def _refuse(self, code: int, message: str | None = None, **headers: str) -> None:
        """Answer without passing anything on. What belongs to the request must not be
        read as the next one: it is read here, or the connection ends."""
        length = self._length()
        try:
            if length:                  # unread, it could reset the line before the answer
                self.connection.settimeout(5)
                self.rfile.read(min(length, 1 << 20))
        except OSError:
            pass
        self.connection.settimeout(None)
        self.send_response(code, message)
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.send_header("Content-Length", "0")
        if length != 0:
            self.send_header("Connection", "close")     # and the handler ends it
        self.end_headers()

    def _allowed(self, host: str) -> bool:
        h = looked_up((host or "").split(":")[0])
        return allowed(host, self.domains) and not any(
            fnmatchcase(h, n) or h.endswith("." + n) for n in self.never)

    def _is_neo(self, ip: str) -> bool:
        """Neo set up at a bare IP address has no name to refuse, and an IP
        has many spellings: look at what is dialled."""
        return ip in self.never or _neos(ip)

    def _deny(self, host: str) -> None:
        self.denied.append(host)
        self._refuse(403, "Egress denied by app allow-list")

    def _reach(self, host: str, port: int) -> socket.socket | None:
        """A connection to ``host``, or None to refuse it."""
        return _dial(host, port, self._is_neo) if self._allowed(host) else None

    def _ask(self) -> None:         # a caller that has to say who it is: browser_door
        self._deny("")

    def do_CONNECT(self):
        host, _, port = self.path.rpartition(":")
        try:
            up = self._reach(host, int(port or 443))
        except PermissionError:
            return self._ask()
        except ValueError:
            up = None
        except OSError:
            return self._refuse(502)
        if up is None:
            return self._deny(host)
        self.send_response(200, "Connection Established")
        self.end_headers()
        self.close_connection = True    # what is left of the tunnel is not a request
        self._pump(self.connection, up)

    def _forward_plain(self):
        if "Transfer-Encoding" in self.headers:     # where it ends is not read here
            return self._refuse(411)
        length = self._length()
        if length is None:
            return self._refuse(400)
        u = urlsplit(self.path)
        try:
            up = self._reach(u.hostname or "", u.port or 80)
        except PermissionError:
            return self._ask()
        except ValueError:
            up = None
        except OSError:
            return self._refuse(502)
        if up is None:
            return self._deny(u.hostname or "")
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        head = f"{self.command} {path} HTTP/1.1\r\n".encode()
        for k, v in self.headers.items():
            # One request per connection: the next one may be for another host, and
            # the bytes after this head go to this one.
            if k.lower() not in ("proxy-connection", "proxy-authorization", "connection"):
                head += f"{k}: {v}\r\n".encode()
        head += b"Connection: close\r\n\r\n"
        if not self._send(up, head, length):
            self.close_connection = True
            return
        # Only the answer from here on. What the client sends next is another request,
        # perhaps for another host and with its proxy ticket in it: the handler reads it.
        self.close_connection = not self._pump(up, self.connection, answer=True)

    def _send(self, up: socket.socket, head: bytes, length: int) -> bool:
        """The request, its body as it comes. False when it did not get there whole; ``up``
        is closed then, and what it answered to the part it took has been passed on."""
        try:
            up.sendall(head)
            while length:
                part = self.rfile.read1(min(length, 65536))
                if not part:                    # the client is gone
                    up.close()
                    return False
                length -= len(part)
                up.sendall(part)
            return True
        except OSError:
            pass
        try:
            up.settimeout(20)
            while data := up.recv(65536):
                self.connection.sendall(data)
        except OSError:
            pass
        up.close()
        return False

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_OPTIONS = do_PATCH = _forward_plain

    def _pump(self, a: socket.socket, b: socket.socket, **kw) -> bool:
        return _pump(a, b, **kw)


class _Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class EgressProxy:
    """Context manager: `with EgressProxy(domains) as p: ... p.url`."""

    def __init__(self, domains: set[str], host: str = "127.0.0.1", port: int = 0,
                 never: set[str] | None = None):
        self.domains = {d.lower() for d in domains if d}
        self.never = frozenset(n.lower() for n in (never or ()) if n)
        self.host = host
        # 0 = an ephemeral port, which is what a one-shot run wants. A
        # SERVICE app's proxy is a long-lived sidecar its unit points at by
        # number, so that one passes the port it was assigned.
        self.port = int(port)
        self._srv: _Server | None = None
        self._thread: threading.Thread | None = None
        self.url = ""
        self._denied: list[str] = []

    def __enter__(self) -> "EgressProxy":
        self._denied = []
        handler = type("_RunHandler", (_Handler,),
                       {"domains": frozenset(self.domains), "never": self.never,
                        "denied": self._denied})
        self._srv = _Server((self.host, self.port), handler)
        self.url = f"http://{self.host}:{self._srv.server_address[1]}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True,
                                        name="app-egress-proxy")
        self._thread.start()
        return self

    @property
    def denied(self) -> list[str]:
        return list(self._denied)

    def __exit__(self, *exc) -> None:
        if self._srv:
            self._srv.shutdown()
            self._srv.server_close()


def _pump(a: socket.socket, b: socket.socket, idle: float | None = 60, *,
          answer: bool = False) -> bool:
    """Carry bytes both ways until either side hangs up. Closes ``b``.

    ``answer``: only from ``a`` to ``b``, and ``a`` is closed. It ends, with True, when
    ``b`` has something to say, which is left unread.

    ``idle`` is None for a connection that is allowed to go quiet (a CDP
    websocket says nothing while a page loads); the run's RuntimeMaxSec is
    what bounds it.
    """
    try:
        watch = select.poll()       # select() cannot take a descriptor above 1023
        ends = {a.fileno(): (a, b), b.fileno(): (b, a)}
        for fd in ends:
            watch.register(fd, select.POLLIN)
        while True:
            r = watch.poll(None if idle is None else idle * 1000)
            if not r:
                break
            for fd, _ in r:
                src, dst = ends[fd]
                if answer and src is b:
                    return True
                data = src.recv(65536)
                if not data:
                    return False
                dst.sendall(data)
    except (OSError, ValueError):
        pass
    finally:
        try:
            (a if answer else b).close()
        except OSError:
            pass
    return False


def _rewrite_host(head: bytes, host: str) -> bytes:
    """Return the HTTP request head with its Host header pointed at ``host``.

    The relay listens on loopback, so the client addresses it as
    ``127.0.0.1:<port>``; Cloudflare routes a quick tunnel by name and answers
    404 for a Host it does not recognise. Only the Host line changes - the
    websocket key, the upgrade headers and the request path are the client's.
    """
    lines = head.split(b"\r\n")
    out = [lines[0]]
    for ln in lines[1:]:
        out.append(f"Host: {host}".encode() if ln[:5].lower() == b"host:" else ln)
    return b"\r\n".join(out)


def _inject_headers(head: bytes, headers: dict[str, str] | None) -> bytes:
    """Return ``head`` with ``headers`` set, replacing any same-named line.

    The relay adds the device gate's ``Authorization`` on the way OUT, so the
    bearer token lives only in this (server-side) process and never in the
    sandbox: whatever the script sends for that header is dropped.
    """
    if not headers:
        return head
    names = {k.strip().lower().encode() for k in headers}
    lines = head.split(b"\r\n")
    out = [lines[0]]
    for ln in lines[1:]:
        if ln.split(b":", 1)[0].strip().lower() in names:
            continue
        out.append(ln)
    for k, v in headers.items():
        out.append(f"{k}: {v}".encode())
    return b"\r\n".join(out)


_LOOPBACK = ("127.0.0.1", "localhost", "::1")


class BridgeRelay:
    """A loopback front door for ONE ``wss://`` CDP endpoint.

    Playwright's CDP websocket is the one network path in the library that
    never consults the environment's proxy: ``WebSocketTransport`` hard-codes
    its agent (``playwright-core/src/server/transport.ts``), where every other
    path calls ``getProxyForUrl`` first. Inside the app sandbox
    (``IPAddressDeny=any`` bar loopback) that means ``connect_over_cdp`` is
    blackholed rather than proxied or refused, so it hangs to its timeout and
    the run reports a dead bridge while the tunnel is answering 200
    (verified against playwright 1.61.0; every ``device_browser``
    run had failed this way since the entitlement shipped).

    Loopback IS reachable from the sandbox, so the run connects here in plain
    ``ws://`` and this carries the bytes out over TLS. The upstream is fixed
    at construction and the request path must match it exactly: this is a
    door to one browser, not a proxy a script can aim somewhere else.

    ``BridgeRelay(None)`` is a no-op with an empty ``url``, so a run with no
    device needs no branch around it.

    ``headers`` (the device gate's bearer, from ``devices.cdp_headers``) are
    added to the upstream upgrade request here, outside the sandbox. The
    script connects to the relay with no credential at all.
    """

    def __init__(self, ws_url: str | None, host: str = "127.0.0.1",
                 headers: dict[str, str] | None = None, policy_factory=None):
        self.ws_url = ws_url or ""
        self.host = host
        self._headers = dict(headers or {})
        # With a lease, every connection's CDP frames go through
        # the broker's policy (cdp_filter.pump) instead of the byte pump.
        self._policy_factory = policy_factory
        self.policies: list = []
        self._live: dict[threading.Thread, socket.socket] = {}
        self._ending = False            # the run is over: nobody new gets through
        self._lock = threading.Lock()   # for the two above, together
        self.url = ""
        self._srv: _Server | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "BridgeRelay":
        if not self.ws_url:
            return self
        u = urlsplit(self.ws_url)
        secure = u.scheme in ("wss", "https")
        upstream = ((u.hostname or ""), u.port or (443 if secure else 80))
        path = u.path or "/"
        relay = self

        class _RelayHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):  # quiet
                pass

            def handle_one_request(self):        # not an HTTP server: a door
                relay._serve(self.connection, upstream, secure, path)
                self.close_connection = True

        self._srv = _Server((self.host, 0), _RelayHandler)
        port = self._srv.server_address[1]
        self.url = f"ws://{self.host}:{port}{path}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True,
                                        name="app-bridge-relay")
        self._thread.start()
        return self

    def _serve(self, conn: socket.socket, upstream: tuple[str, int],
               secure: bool, path: str) -> None:
        head = b""
        try:
            while b"\r\n\r\n" not in head and len(head) < 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                head += chunk
        except OSError:
            return
        head, end, rest = head.partition(b"\r\n\r\n")
        early = b""
        try:
            target = head.split(b"\r\n", 1)[0].split(b" ")[1].decode()
        except (IndexError, UnicodeDecodeError):
            return
        if self._ending:
            return
        if target != path:
            conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            return
        if self._policy_factory is not None:
            from neo.domain import cdp_filter
            # Commands that came along with the request are commands too: they
            # go past the policy, not straight to the browser.
            early, rest = rest, b""
            head = cdp_filter.strip_extensions(head) if end else None
            if head is None:
                try:
                    conn.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
                except OSError:
                    pass
                return
        try:
            # A loopback address is the device relay Neo opened itself
            # (neo/web/cdp_relay.py). Any other host came from the device's
            # own report, and its name can point somewhere else by now.
            up: socket.socket = (
                socket.create_connection(upstream, timeout=20) if upstream[0] in _LOOPBACK
                else net_reach.connect(*upstream, 20, allow=()))
            if secure:
                up = ssl.create_default_context().wrap_socket(
                    up, server_hostname=upstream[0])
            up.settimeout(None)
            up.sendall(_inject_headers(_rewrite_host(head, upstream[0]), self._headers)
                       + b"\r\n\r\n" + rest)
        except (OSError, ssl.SSLError):
            try:
                conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
            return
        me = threading.current_thread()
        with self._lock:                # either __exit__ sees it, or it sees __exit__
            if self._ending:
                up.close()
                return
            if self._policy_factory is not None:
                self._live[me] = conn
        if self._policy_factory is not None:
            from neo.domain import browser_broker as _bb, cdp_filter
            try:
                pol = self._policy_factory()        # raises when it cannot be strict
                self.policies.append(pol)
                cdp_filter.pump(conn, up, pol.check, pol.observe, _bb.refusal_frame,
                                client_prebuf=early,
                                outbox=pol.outbox, released=pol.released,
                                inbox=pol.inbox, tick=pol.tick, hang_up=pol.hang_up,
                                hung_up=pol.hung_up, give_up=pol.give_up)
            finally:
                for s_ in (conn, up):
                    try:
                        s_.close()
                    except OSError:
                        pass
                self._live.pop(me, None)
            return
        _pump(conn, up, idle=None)

    def __exit__(self, *exc) -> None:
        with self._lock:
            self._ending = True
        if self._srv:
            self._srv.shutdown()
            self._srv.server_close()
        # A connection ends in order (cdp_filter.pump): if this process ended
        # first, the browser would send on what is still held.
        from neo.domain import cdp_filter
        live = list(self._live.items())
        for _, conn in live:
            try:
                conn.shutdown(socket.SHUT_RD)
            except OSError:
                pass
        end = time.monotonic() + cdp_filter.FINISH_SECS + 2
        for t, _ in live:
            t.join(max(0.0, end - time.monotonic()))


def _main() -> int:                             # pragma: no cover — a unit
    """Run as the egress sidecar of ONE service app (``neo-app-<slug>-egress``).

    A service app runs under ``IPAddressDeny=any``, and that filter is applied
    to the cgroup — so a proxy inside the app's own unit would be blocked
    exactly as hard as the app. It therefore has to be a separate unit, which
    is this. The allow-list arrives in the environment because systemd
    rewrites the unit on every install: the list is Neo's, read off the
    record, never anything the app can edit at runtime.
    """
    import os
    import signal
    port = int(_env_get("NEO_EGRESS_PORT") or 0)
    domains = {d.strip().lower() for d in
               (_env_get("NEO_EGRESS_DOMAINS") or "").split(",") if d.strip()}
    never = {d.strip().lower() for d in
             (_env_get("NEO_EGRESS_NEVER") or "").split(",") if d.strip()}
    if not port:
        print("NEO_EGRESS_PORT (or legacy ECHO_EGRESS_PORT) is required", flush=True)
        return 2
    # A plain service app's sidecar listens on the app's own
    # 127.89 address (the only one its unit may reach). Loopback only.
    host = (_env_get("NEO_EGRESS_HOST") or "127.0.0.1").strip()
    if not host.startswith("127."):
        print(f"NEO_EGRESS_HOST must be a loopback address, got {host!r}", flush=True)
        return 2
    with EgressProxy(domains, host=host, port=port, never=never) as p:
        print(f"egress proxy on {p.url} for {sorted(domains) or '(nothing)'}", flush=True)
        stop = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
        stop.wait()
    return 0


if __name__ == "__main__":                      # pragma: no cover
    raise SystemExit(_main())
