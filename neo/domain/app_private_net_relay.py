"""Host-side relay for a private_network service app. Stdlib only.

Runs as ``neo-app-<slug>-netrelay.service``: DynamicUser, NO capabilities,
IPAddressAllow = 127.0.0.1 + the declared hosts' pinned IPs. It is
bind-mounted ALONE into its sandbox (like app_egress_proxy.py), so it imports
nothing from Neo.

The app's network namespace has no uplink. This process is the only door,
and it opens exactly four ways, all over one unix socket whose peer must be
uid 0 (the app unit's kuid; no other unit can see the socket's directory):

  {"op":"tcp","ip":I,"port":P}  connect I:P, then splice    ((I,P) declared)
  {"op":"udp","ip":I,"port":P}  UDP to I:P, datagrams framed as u16 len+bytes
  {"op":"proxy"}                connect 127.0.0.1:EGRESS_PORT (the app's
                                existing allow-list proxy), then splice
  {"op":"listen"}               park as an ingress slot; when nginx (or
                                Neo's health probe) connects to
                                127.0.0.1:LISTEN_PORT the relay writes b"G"
                                and splices the two

Anything else — another IP, another port, a header that is not one of these
— is refused with "ERR ..." and closed.
"""
from __future__ import annotations

import json
import os
import queue
import socket
import struct
import sys
import threading
import time

MAX_HEADER = 512
MAX_CONNS = 256
MAX_IDLE_SLOTS = 16
SLOT_WAIT_S = 5.0
CONNECT_TIMEOUT_S = 15.0
UDP_IDLE_S = 180.0

def _env_get(name, default=None, environ=None):
    """NEO_<x> first, legacy ECHO_<x> second (stdlib copy of neo.core.config.env_get)."""
    e = os.environ if environ is None else environ
    b = name[4:] if name.startswith("NEO_") else name[5:] if name.startswith("ECHO_") else name
    return e["NEO_" + b] if "NEO_" + b in e else e.get("ECHO_" + b, default)


def _env_req(env, name):
    """Like ``env[name]`` (KeyError when neither spelling is present)."""
    v = _env_get(name, None, env)
    if v is None:
        raise KeyError(name)
    return v



class Relay:
    def __init__(self, *, sock_path: str, listen_port: int, egress_port: int,
                 endpoints, peer_uid: int = 0,
                 listen_host: str = "127.0.0.1", egress_host: str = "127.0.0.1"):
        self.sock_path = sock_path
        self.listen_port = int(listen_port)
        self.egress_port = int(egress_port)
        self.endpoints = frozenset((str(ip), int(p)) for ip, p in endpoints)
        self.peer_uid = int(peer_uid)
        self.listen_host = listen_host
        self.egress_host = egress_host
        self.slots: "queue.Queue[socket.socket]" = queue.Queue(MAX_IDLE_SLOTS)
        self.conns = threading.BoundedSemaphore(MAX_CONNS)

    # ------------------------------------------------------------ control --
    def peer_ok(self, conn: socket.socket) -> bool:
        try:
            cred = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                   struct.calcsize("3i"))
        except OSError:
            return False
        _pid, uid, _gid = struct.unpack("3i", cred)
        return uid == self.peer_uid

    def handle(self, conn: socket.socket) -> None:
        """One unix connection from the app's netns."""
        if not self.peer_ok(conn):
            _close(conn)
            return
        try:
            hdr = _read_header(conn)
            op = hdr.get("op")
            if op == "tcp":
                ep = self._endpoint(hdr)
                up = socket.create_connection(ep, timeout=CONNECT_TIMEOUT_S)
                up.settimeout(None)
                conn.sendall(b"OK\n")
                splice(conn, up)
            elif op == "udp":
                ep = self._endpoint(hdr)
                up = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                up.connect(ep)
                conn.sendall(b"OK\n")
                udp_pump(conn, up)
            elif op == "proxy":
                up = socket.create_connection((self.egress_host, self.egress_port),
                                              timeout=CONNECT_TIMEOUT_S)
                up.settimeout(None)
                conn.sendall(b"OK\n")
                splice(conn, up)
            elif op == "listen":
                try:
                    self.slots.put_nowait(conn)
                except queue.Full:
                    raise Refused("too many idle ingress slots")
                return                       # ownership moved to the slot queue
            else:
                raise Refused(f"unknown op {op!r}")
        except Refused as e:
            _err(conn, str(e))
        except (OSError, ValueError) as e:
            _err(conn, f"{type(e).__name__}: {e}")

    def _endpoint(self, hdr: dict) -> tuple[str, int]:
        if set(hdr) != {"op", "ip", "port"}:
            raise Refused("header must be exactly op, ip, port")
        ip, port = hdr.get("ip"), hdr.get("port")
        if not isinstance(ip, str) or type(port) is not int \
                or (ip, port) not in self.endpoints:
            raise Refused(f"{ip!r}:{port!r} is not a declared endpoint")
        return ip, port

    def ingress(self, client: socket.socket) -> None:
        """A host-side TCP client (nginx, a health probe) → one parked slot."""
        deadline = time.monotonic() + SLOT_WAIT_S
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                _close(client)
                return
            try:
                slot = self.slots.get(timeout=left)
            except queue.Empty:
                _close(client)
                return
            try:
                slot.sendall(b"G")
            except OSError:
                _close(slot)                 # stale slot (app restarted): next
                continue
            splice(client, slot)
            return

    # -------------------------------------------------------------- serve --
    def serve(self) -> None:                 # pragma: no cover — exercised live
        try:
            os.unlink(self.sock_path)
        except FileNotFoundError:
            pass
        us = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        us.bind(self.sock_path)
        # 0666: the peer is a DIFFERENT uid (kuid 0 of the app unit). The
        # SO_PEERCRED check in handle() is the actual gate.
        os.chmod(self.sock_path, 0o666)
        us.listen(64)
        ts = socket.create_server((self.listen_host, self.listen_port), backlog=64)
        threading.Thread(target=self._accept, args=(ts, self.ingress), daemon=True).start()
        self._accept(us, self.handle)

    def _accept(self, srv: socket.socket, fn) -> None:  # pragma: no cover
        while True:
            c, _ = srv.accept()
            if not self.conns.acquire(blocking=False):
                _close(c)
                continue

            def run(c=c):
                try:
                    fn(c)
                finally:
                    self.conns.release()
            threading.Thread(target=run, daemon=True).start()


class Refused(Exception):
    pass


# -------------------------------------------------------------- plumbing --

def _read_header(conn: socket.socket) -> dict:
    buf = b""
    while b"\n" not in buf:
        chunk = conn.recv(MAX_HEADER - len(buf))
        if not chunk:
            raise Refused("closed before header")
        buf += chunk
        if len(buf) >= MAX_HEADER and b"\n" not in buf:
            raise Refused("header too long")
    line, _ = buf.split(b"\n", 1)            # the client waits for OK: no excess
    hdr = json.loads(line.decode("utf-8"))
    if not isinstance(hdr, dict):
        raise Refused("header must be an object")
    return hdr


def _err(conn: socket.socket, msg: str) -> None:
    try:
        conn.sendall(f"ERR {msg}\n".encode()[:MAX_HEADER])
    except OSError:
        pass
    _close(conn)


def _close(s: socket.socket) -> None:
    try:
        s.close()
    except OSError:
        pass


def _pump(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            b = src.recv(65536)
            if not b:
                break
            dst.sendall(b)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def splice(a: socket.socket, b: socket.socket) -> None:
    t = threading.Thread(target=_pump, args=(b, a), daemon=True)
    t.start()
    _pump(a, b)
    t.join()
    _close(a)
    _close(b)


def read_frame(s: socket.socket) -> bytes | None:
    hdr = _recv_exact(s, 2)
    if hdr is None:
        return None
    (n,) = struct.unpack("!H", hdr)
    return _recv_exact(s, n) if n else b""


def write_frame(s: socket.socket, data: bytes) -> None:
    s.sendall(struct.pack("!H", len(data)) + data)


def _recv_exact(s: socket.socket, n: int) -> bytes | None:
    buf = b""
    while len(buf) < n:
        c = s.recv(n - len(buf))
        if not c:
            return None
        buf += c
    return buf


def udp_pump(conn: socket.socket, up: socket.socket) -> None:
    up.settimeout(UDP_IDLE_S)

    def down():
        try:
            while True:
                write_frame(conn, up.recv(65535))
        except OSError:
            pass
        finally:
            _close(conn)
    threading.Thread(target=down, daemon=True).start()
    try:
        while True:
            d = read_frame(conn)
            if d is None:
                break
            up.send(d)
    except OSError:
        pass
    finally:
        _close(up)
        _close(conn)


def from_env(env=os.environ) -> Relay:
    eps = []
    for item in (x for x in _env_get("NEO_NETRELAY_ENDPOINTS", "", env).split(",") if x):
        ip, _, port = item.rpartition(":")
        eps.append((ip, int(port)))
    return Relay(sock_path=_env_req(env, "NEO_NETRELAY_SOCK"),
                 listen_port=int(_env_req(env, "NEO_NETRELAY_LISTEN_PORT")),
                 egress_port=int(_env_req(env, "NEO_NETRELAY_EGRESS_PORT")),
                 endpoints=eps)


if __name__ == "__main__":                     # pragma: no cover
    r = from_env()
    print(f"netrelay: endpoints {sorted(r.endpoints)}, ingress "
          f"127.0.0.1:{r.listen_port}, proxy 127.0.0.1:{r.egress_port}", file=sys.stderr)
    r.serve()
