"""Who is listening on this server's TCP ports, read from the kernel.

A service app is told its port by Neo, so an answer on that port proves nothing
by itself: a service left over from a deleted app may be the one answering.
Every service unit runs as a user id of its own, and the kernel says which user
id owns each listening socket.
"""
from __future__ import annotations

import ipaddress
import struct

_TABLES = ("/proc/net/tcp", "/proc/net/tcp6")
_LISTEN = "0A"


def _addr(hexed: str) -> str:
    raw = bytes.fromhex(hexed)
    words = struct.unpack(f">{len(raw) // 4}I", raw)
    ip = ipaddress.ip_address(struct.pack(f"<{len(words)}I", *words))
    return str(getattr(ip, "ipv4_mapped", None) or ip)


def listeners() -> list[tuple[str, int, int]] | None:
    """(address, port, user id) of every listening TCP socket. None when the
    kernel's table cannot be read, which callers must not take for "nobody"."""
    out: list[tuple[str, int, int]] = []
    read = False
    for table in _TABLES:
        try:
            with open(table, encoding="ascii") as f:
                lines = f.read().splitlines()[1:]
        except OSError:
            continue        # no IPv6 on this server, or not Linux
        read = True
        for ln in lines:
            c = ln.split()
            if len(c) > 7 and c[3] == _LISTEN:
                host, port = c[1].rsplit(":", 1)
                out.append((_addr(host), int(port, 16), int(c[7])))
    return out if read else None


def owners(host: str, port: int) -> set[int] | None:
    """The user ids that answer a connection to ``host:port``."""
    found = listeners()
    if found is None:
        return None
    here = [(a, uid) for a, p, uid in found if p == int(port)]
    exact = {uid for a, uid in here if a == host}
    return exact or {uid for a, uid in here if a in ("0.0.0.0", "::")}


def in_use() -> set[int]:
    """Every port somebody listens on, on any address of this server."""
    return {p for _, p, _ in listeners() or []}
