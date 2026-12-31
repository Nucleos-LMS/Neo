"""A CDP-aware websocket pump: the broker relay's teeth.

``BridgeRelay`` used to be a byte pump (``_pump``): whatever the sandboxed
script sent reached the device's Chrome. With a lease it pumps through here
instead. Every client->browser text frame is parsed as a CDP command and put
to the lease's ``CdpPolicy``; a refused command never leaves the server — the
script gets a CDP error reply for that id, so it fails loudly on that call.
The command goes on as Neo read it, written out again, so the browser cannot
read it another way. Every browser->client frame is forwarded, without cookies
and sign-in headers, and also read, so the policy learns which session is which target, which targets the lease opened
(its tabs and their popups) and where they navigate — that is how every page
of a lease lands in the pane without the script's cooperation.

The policy may also put commands of its own on the wire (``outbox``: watch
where tabs go, hold back a request for Neo itself), replace a command
(``check`` returns the new message), make one wait (``check`` returns False,
``released`` hands it back later) and keep a browser message from the
script (``observe`` returns False: the answers to its own commands).

When the script's side ends, the browser's side does not end with it at once:
a browser sends on every request that was held on a connection that goes
away. ``hang_up`` tells the policy, and the browser is still read and
answered until ``hung_up`` says that nothing is left to hold (FINISH_SECS at
most, then ``give_up``).

RFC 6455 only as far as CDP needs it: text/continuation/close/ping/pong,
no extensions (the relay strips ``Sec-WebSocket-Extensions`` from the
upgrade, so nothing is compressed).
"""
from __future__ import annotations

import json
import logging
import os
import re
import select
import socket
import struct
import time
from collections import deque
from typing import Callable, Optional, Union

log = logging.getLogger(__name__)

_SECRET = re.compile(rb"cookie|authorization|headerstext", re.I)
_SECRET_KEY = re.compile(r"cookie|^(?:proxy-)?authorization$|headerstext$", re.I)
_MAX_MSG = 100 * 1024 * 1024     # one message, in one frame or many; Chrome takes no more
FINISH_SECS = 10.0      # the browser's side may outlive the script's by this
SEND_SECS = 10.0        # the script may keep us waiting this long before we look around


class _NotLookedAt(ValueError):
    """The policy failed on a browser message, so nobody may have it."""


class _Reader:
    """Incremental frame reader over one socket."""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.buf = bytearray()          # grows and shrinks in place
        self.eof = False
        self.todo: deque = deque()      # frames read and not handled yet

    def fill(self) -> bool:
        try:
            chunk = self.sock.recv(65536)
        except (OSError, ValueError):
            chunk = b""
        if not chunk:
            self.eof = True
            return False
        self.buf += chunk
        return True

    def frames(self):
        """Yield complete frames as (fin, opcode, payload, raw_bytes)."""
        while True:
            b = self.buf
            if len(b) < 2:
                return
            if b[0] & 0x70:          # compressed or the like: it cannot be read
                raise ValueError("an extension nobody agreed on")
            fin, op = b[0] & 0x80, b[0] & 0x0F
            masked, ln = b[1] & 0x80, b[1] & 0x7F
            i = 2
            if ln == 126:
                if len(b) < 4:
                    return
                ln = struct.unpack(">H", b[2:4])[0]
                i = 4
            elif ln == 127:
                if len(b) < 10:
                    return
                ln = struct.unpack(">Q", b[2:10])[0]
                i = 10
            if ln > _MAX_MSG:
                raise ValueError("frame too large")
            mask = b""
            if masked:
                if len(b) < i + 4:
                    return
                mask = b[i:i + 4]
                i += 4
            if len(b) < i + ln:
                return
            raw = bytes(memoryview(b)[:i + ln])
            del b[:i + ln]
            payload = raw[i:]
            if masked:
                payload = _xor(payload, mask)
            yield bool(fin), op, payload, raw


class _Script:
    """Sends to the script. One that does not read may not hold up everything
    else: each round of ``_carry`` waits for it SEND_SECS in all, then the
    connection ends (TimeoutError, an OSError)."""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.left = SEND_SECS

    def sendall(self, data: bytes) -> None:
        began = time.monotonic()
        self.sock.settimeout(max(self.left, 0.01))
        try:
            self.sock.sendall(data)
        except TimeoutError:
            log.warning("cdp_filter: the script does not read; connection closed")
            raise
        finally:
            self.left -= time.monotonic() - began


def _xor(data: bytes, mask: bytes) -> bytes:
    if not data:
        return data
    n = len(data)
    m = (mask * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(m, "big")).to_bytes(n, "big")


def encode(payload: bytes, opcode: int = 0x1, masked: bool = False) -> bytes:
    head = bytes([0x80 | opcode])
    n = len(payload)
    mbit = 0x80 if masked else 0
    if n < 126:
        head += bytes([mbit | n])
    elif n < 65536:
        head += bytes([mbit | 126]) + struct.pack(">H", n)
    else:
        head += bytes([mbit | 127]) + struct.pack(">Q", n)
    if masked:
        mask = os.urandom(4)
        return head + mask + _xor(payload, mask)
    return head + payload


def _without_secrets(v):
    """A network event without the cookies and sign-in headers in it."""
    if isinstance(v, dict):
        return {k: ([] if isinstance(x, list) else _without_secrets(x) if isinstance(x, dict) else "")
                if _SECRET_KEY.search(k) else _without_secrets(x) for k, x in v.items()}
    if isinstance(v, list):    # also headers as [{"name": ..., "value": ...}]
        return [_without_secrets(x) for x in v
                if not (isinstance(x, dict) and _SECRET_KEY.search(str(x.get("name") or "")))]
    return v


_HEADER = re.compile(rb"([!#$%&'*+.^_`|~0-9A-Za-z-]+):[^\r\n\0]*")


def strip_extensions(head: bytes) -> bytes | None:
    """An upgrade request head without ``Sec-WebSocket-Extensions``, so the
    upstream never negotiates permessage-deflate (we must read the frames).
    None when the head is not one plain request without a body: the browser's
    side could read such a head another way than we do."""
    first, *lines = head.split(b"\r\n")
    if not re.fullmatch(rb"GET [!-~]+ HTTP/1\.1", first):
        return None
    out = [first]
    for ln in lines:
        m = _HEADER.fullmatch(ln)
        if not m or m[1].lower() in (b"content-length", b"transfer-encoding"):
            return None
        if m[1].lower() != b"sec-websocket-extensions":
            out.append(ln)
    return b"\r\n".join(out)


def pump(client: socket.socket, upstream: socket.socket,
         check: Callable[[dict], Union[str, dict, bool, None]],
         observe: Callable[[dict], Optional[bool]],
         refuse: Callable[[dict, str], dict],
         upstream_prebuf: bytes = b"", client_prebuf: bytes = b"",
         outbox: Callable[[], list[dict]] | None = None,
         released: Callable[[], list[dict]] | None = None,
         inbox: Callable[[], list[dict]] | None = None,
         tick: Callable[[], None] | None = None,
         hang_up: Callable[[], None] | None = None,
         hung_up: Callable[[], bool] | None = None,
         give_up: Callable[[], None] | None = None) -> None:
    """Carry one CDP websocket between ``client`` (the sandboxed script) and
    ``upstream`` (the browser), applying ``check`` to every client command
    and ``observe`` to every browser message. Returns when either side ends.
    After each message, ``outbox`` gives what the policy itself has to say to
    the browser, ``inbox`` what it has to say to the client, and ``released``
    client commands to check again. ``tick`` is called about once a second.

    The upstream's HTTP 101 response is forwarded first, untouched."""
    cr, ur = _Reader(client), _Reader(upstream)
    cr.buf, ur.buf = bytearray(client_prebuf), bytearray(upstream_prebuf)
    script = _Script(client)
    # 1) the handshake response: bytes up to the blank line go straight through
    while b"\r\n\r\n" not in ur.buf:
        if not ur.fill():
            return
    hs, _, rest = ur.buf.partition(b"\r\n\r\n")
    try:
        script.sendall(hs + b"\r\n\r\n")
    except OSError:
        return
    if not hs.split(b"\r\n", 1)[0].split(b" ")[1:2] == [b"101"]:
        return
    ur.buf = rest
    frag = {id(cr): bytearray(), id(ur): bytearray()}

    def _to_client(msg: dict, data: bytes) -> bytes | None:
        """``msg`` for the script without its secrets; None when it has none."""
        if str(msg.get("method") or "").startswith(("Network.", "Fetch.")) and _SECRET.search(data):
            return encode(json.dumps(_without_secrets(msg)).encode())
        return None

    def _on_text(side: _Reader, data: bytes) -> tuple[bytes | None, bytes | None]:
        """(reply, instead): ``reply`` goes to the CLIENT and nothing is
        forwarded; ``instead`` is forwarded in place of the message (empty:
        nothing is). (None, None) forwards it as it came. ValueError ends the
        connection: the client sent garbage, or the policy could not look."""
        try:
            msg = json.loads(data)
        except ValueError:
            if side is ur:
                return None, None
            raise    # garbage from the client ends the connection
        if not isinstance(msg, dict):
            if side is ur:
                return None, None
            raise ValueError("not a command")
        if side is cr:
            why = check(msg)
            if why is False:                      # held: it comes back by ``released``
                return None, b""
            if isinstance(why, dict):
                return None, encode(json.dumps(why).encode(), masked=True)
            if why:
                return encode(json.dumps(refuse(msg, why)).encode()), None
            # What was checked is what is sent: a name given twice could mean
            # one thing here and another in the browser.
            return None, encode(json.dumps(msg).encode(), masked=True)
        else:
            try:
                if observe(msg) is False:
                    return None, b""
            except Exception as e:  # noqa: BLE001 — not looked at, so not handed over
                log.warning("cdp_filter: observe failed; connection closed", exc_info=True)
                raise _NotLookedAt("not looked at") from e
            return None, _to_client(msg, data)

    def _policy_says() -> None:
        while True:
            for own in (outbox() if outbox else ()):
                upstream.sendall(encode(json.dumps(own).encode(), masked=True))
            for own in (inbox() if inbox else ()):
                data = json.dumps(own).encode()
                script.sendall(_to_client(own, data) or encode(data))
            again = released() if released else []
            if not again:
                return
            for held in again:
                data = json.dumps(held).encode()
                reply, instead = _on_text(cr, data)
                if reply is not None:
                    script.sendall(reply)
                elif instead != b"":
                    upstream.sendall(instead or encode(data, masked=True))

    def _finish() -> None:
        """The script is gone: read and answer the browser until the policy
        holds nothing any more."""
        try:
            hang_up()
            end = time.monotonic() + FINISH_SECS
            while time.monotonic() < end:
                ur.todo.extend(ur.frames())
                while ur.todo:
                    fin, op, payload, _ = ur.todo.popleft()
                    if op == 0x8:
                        return
                    if op == 0x9:
                        upstream.sendall(encode(payload, 0xA, masked=True))
                    if op not in (0x0, 0x1):
                        continue
                    _add(frag[id(ur)], payload)
                    if fin:
                        data, frag[id(ur)] = bytes(frag[id(ur)]), bytearray()
                        try:
                            _on_text(ur, data)
                        except _NotLookedAt:      # goes to nobody here; what is
                            pass                  # held still has to be answered
                done = hung_up()
                for own in (outbox() if outbox else ()):
                    done = False
                    upstream.sendall(encode(json.dumps(own).encode(), masked=True))
                if done:
                    return
                if not (getattr(upstream, "pending", None) and upstream.pending()) \
                        and not _readable([upstream], 0.05):
                    continue
                if not ur.fill():
                    return
            log.warning("cdp_filter: the browser's side was closed with work left")
        except (OSError, ValueError):
            pass                                  # the browser is gone too
        if give_up:
            give_up()

    try:
        _carry(script, client, upstream, cr, ur, frag, _on_text, _policy_says, tick)
    finally:
        try:
            client.shutdown(socket.SHUT_WR)       # it need not wait for this
        except OSError:
            pass
        if hang_up and hung_up and not ur.eof:
            _finish()
        elif give_up:                             # the browser went first
            give_up()


def _readable(socks: list, secs: float) -> list:
    """The ones with something to read, or that ended: reading says which. Not
    select(): it cannot take a descriptor above 1023, and a busy Neo has more
    files open than that. ValueError for one that is closed on our side."""
    watch, by = select.poll(), {}
    for s in socks:
        by[s.fileno()] = s
        watch.register(s, select.POLLIN)
    return [by[fd] for fd, _ in watch.poll(secs * 1000)]


def _add(whole: bytearray, part: bytes) -> None:
    if len(whole) + len(part) > _MAX_MSG:
        raise ValueError("message too large")
    whole += part


def _carry(script: _Script, client, upstream, cr: _Reader, ur: _Reader, frag: dict, _on_text,
           _policy_says, tick) -> None:
    """Both ways, until either side ends."""
    socks = {client: cr, upstream: ur}
    ticked = time.monotonic()
    while True:
        script.left = SEND_SECS
        for side, other in ((cr, upstream), (ur, script)):
            try:
                side.todo.extend(side.frames())
            except ValueError:
                return
            while side.todo:
                fin, op, payload, raw = side.todo.popleft()
                if op in (0x1, 0x2, 0x0):
                    # CDP is text only. A binary message would pass unread, so
                    # it ends the connection, whichever side it came from.
                    if op == 0x2:
                        log.warning("cdp_filter: a binary message; connection closed")
                        try:
                            script.sendall(encode(struct.pack(">H", 1003), 0x8))
                        except OSError:
                            pass
                        return
                    try:
                        _add(frag[id(side)], payload)
                    except ValueError:
                        return
                    if not fin:
                        # buffer continuation frames; forward the whole message later
                        side_raw = side.__dict__.setdefault("_raw", [])
                        side_raw.append(raw)
                        continue
                    data, frag[id(side)] = bytes(frag[id(side)]), bytearray()
                    raws = side.__dict__.pop("_raw", []) + [raw]
                    try:
                        reply, instead = _on_text(side, data)
                    except ValueError:
                        return
                    try:
                        if reply is not None:
                            if side is cr:
                                script.sendall(reply)
                        elif instead is None:
                            other.sendall(b"".join(raws))
                        elif instead:
                            other.sendall(instead)
                        _policy_says()
                    except OSError:
                        return
                elif op not in (0x8, 0x9, 0xA):   # no such kind of message
                    return
                else:   # control frames: ping/pong pass through
                    try:
                        if op == 0x8:             # a close is answered here
                            script.sendall(encode(payload, 0x8))
                            ur.eof = ur.eof or side is ur
                            return
                        other.sendall(raw)
                    except OSError:
                        return
        if cr.eof or ur.eof:
            return
        if tick and time.monotonic() - ticked >= 1:
            ticked = time.monotonic()
            try:
                tick()
            except Exception:  # noqa: BLE001 — what waits goes on waiting
                log.warning("cdp_filter: tick failed", exc_info=True)
            try:
                _policy_says()
            except OSError:
                return
        pend = [s for s in socks if getattr(s, "pending", None) and s.pending()]
        if pend:
            r = pend
        else:
            try:
                r = _readable(list(socks), 1 if tick else 60)
            except (OSError, ValueError):
                return
            if not r:
                continue
        for s in r:
            if not socks[s].fill():
                return
