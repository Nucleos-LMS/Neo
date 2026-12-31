"""Server half of the desktop CDP relay (reverse WebSocket).

WHY. The Neo desktop app used to publish its CDP gate
through an account-less trycloudflare quick tunnel. Quick tunnels are rate
limited per public IP (two Macs on one home IP tripped each other's 429s),
every restart minted a new hostname, and a third party sat in the path of
every byte. The app already makes authenticated outbound connections to Neo,
so it now opens one more: a WebSocket to ``/ws/desktop/cdp-relay``.

For each connected device this module opens a LOOPBACK listener on an
ephemeral port and advertises ``http://127.0.0.1:<port>`` as that device's
``cdp_url``. Every TCP connection accepted there (Playwright's
``/json/version`` GET, then its CDP WebSocket) becomes one "stream" carried
over the device's relay WebSocket to the app, which pipes it into its local
CDP gate. The relay is a byte pipe: the gate still checks the bearer
``cdp_token`` on every request, so a local process that finds the port gets a
401 exactly as it would at the gate itself.

Wire format (binary WS messages), shared with desktop/cdp_relay.js:
    byte 0      type: 1 OPEN (server->app), 2 DATA, 3 CLOSE, 4 PING, 5 PONG
    bytes 1..4  stream id, uint32 big-endian (0 for PING/PONG)
    bytes 5..   payload (DATA only)

One relay per device: a reconnect from the same device replaces the old one.
The registry is in-process (neo-web is one process); the heartbeat handler
reads it through :func:`url_for` to publish the live URL.
"""
from __future__ import annotations

import asyncio
import logging
import struct
import threading
import time
from typing import Any

log = logging.getLogger(__name__)

T_OPEN, T_DATA, T_CLOSE, T_PING, T_PONG = 1, 2, 3, 4, 5
_HDR = struct.Struct(">BI")
READ_CHUNK = 64 * 1024
# The app pings every 20s; a relay with no traffic for this long is dead.
IDLE_DEAD_SECS = 75.0
LISTEN_HOST = "127.0.0.1"


def encode(ftype: int, stream_id: int, payload: bytes = b"") -> bytes:
    return _HDR.pack(ftype, stream_id & 0xFFFFFFFF) + payload


def decode(buf: bytes) -> tuple[int, int, bytes] | None:
    if not isinstance(buf, (bytes, bytearray)) or len(buf) < 5:
        return None
    ftype, sid = _HDR.unpack_from(buf, 0)
    return ftype, sid, bytes(buf[5:])


class DeviceRelay:
    """One device's relay: its WebSocket, its loopback listener, its streams.

    ``send`` is an ``async (bytes) -> None`` that writes one binary WS
    message; ``close_ws`` closes the socket. Kept abstract so the engine is
    testable without Starlette.
    """

    def __init__(self, device_id: str, owner: str, send, close_ws,
                 cdp_token: str | None = None):
        self.device_id = device_id
        self.owner = owner
        self._send = send
        self._close_ws = close_ws
        self.cdp_token = cdp_token
        self.port = 0
        self.server: asyncio.base_events.Server | None = None
        self.streams: dict[int, asyncio.StreamWriter] = {}
        self._next = 1
        self._out: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=256)
        self._writer_task: asyncio.Task | None = None
        self.connected_at = time.time()
        self.last_rx = time.time()
        self.closed = False

    @property
    def url(self) -> str | None:
        return f"http://{LISTEN_HOST}:{self.port}" if self.port and not self.closed else None

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._on_conn, LISTEN_HOST, 0)
        self.port = self.server.sockets[0].getsockname()[1]
        self._writer_task = asyncio.create_task(self._writer())

    async def _writer(self) -> None:
        # One writer, so frames from concurrent streams never interleave
        # mid-send on the WebSocket.
        while True:
            msg = await self._out.get()
            if msg is None:
                return
            try:
                await self._send(msg)
            except Exception:  # noqa: BLE001 — the socket is gone
                await self.close("send failed")
                return

    async def _emit(self, ftype: int, sid: int, payload: bytes = b"") -> None:
        if self.closed:
            return
        await self._out.put(encode(ftype, sid, payload))

    async def _on_conn(self, reader: asyncio.StreamReader,
                       writer: asyncio.StreamWriter) -> None:
        if self.closed:
            writer.close()
            return
        sid = self._next
        self._next = (self._next + 1) & 0xFFFFFFFF or 1
        self.streams[sid] = writer
        await self._emit(T_OPEN, sid)
        try:
            while not self.closed:
                chunk = await reader.read(READ_CHUNK)
                if not chunk:
                    break
                await self._emit(T_DATA, sid, chunk)
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            if self.streams.pop(sid, None) is not None:
                await self._emit(T_CLOSE, sid)
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    async def on_message(self, data: bytes) -> None:
        """A binary message from the app."""
        self.last_rx = time.time()
        f = decode(data)
        if f is None:
            return
        ftype, sid, payload = f
        if ftype == T_DATA:
            w = self.streams.get(sid)
            if w is None:
                return
            try:
                w.write(payload)
                await w.drain()
            except Exception:  # noqa: BLE001 — local client went away
                self.streams.pop(sid, None)
                await self._emit(T_CLOSE, sid)
        elif ftype == T_CLOSE:
            w = self.streams.pop(sid, None)
            if w is not None:
                try:
                    w.close()
                except Exception:  # noqa: BLE001
                    pass
        elif ftype == T_PING:
            await self._emit(T_PONG, 0)
        # T_PONG / unknown: nothing to do (last_rx already refreshed)

    def idle_dead(self, now: float | None = None) -> bool:
        return ((now or time.time()) - self.last_rx) > IDLE_DEAD_SECS

    async def close(self, why: str = "") -> None:
        if self.closed:
            return
        self.closed = True
        _unregister(self)
        if self.server is not None:
            self.server.close()
        for w in list(self.streams.values()):
            try:
                w.close()
            except Exception:  # noqa: BLE001
                pass
        self.streams.clear()
        try:
            self._out.put_nowait(None)
        except asyncio.QueueFull:
            if self._writer_task:
                self._writer_task.cancel()
        try:
            await self._close_ws()
        except Exception:  # noqa: BLE001
            pass
        log.info("cdp relay closed: device=%s owner=%s why=%s",
                 self.device_id, self.owner, why or "-")


# ---------------------------------------------------------------------------
# Registry (in-process; read from the heartbeat's threadpool, hence the lock)

_LOCK = threading.Lock()
_RELAYS: dict[str, DeviceRelay] = {}


def _register(relay: DeviceRelay) -> DeviceRelay | None:
    with _LOCK:
        old = _RELAYS.get(relay.device_id)
        _RELAYS[relay.device_id] = relay
    return old if old is not relay else None


def _unregister(relay: DeviceRelay) -> None:
    with _LOCK:
        if _RELAYS.get(relay.device_id) is relay:
            del _RELAYS[relay.device_id]


def get(device_id: str | None) -> DeviceRelay | None:
    if not device_id:
        return None
    with _LOCK:
        r = _RELAYS.get(device_id)
    if r is None or r.closed or r.idle_dead():
        return None
    return r


def url_for(device_id: str | None) -> str | None:
    """The live relay URL for this device, or None (no relay / dead relay)."""
    r = get(device_id)
    return r.url if r else None


def is_relay_url(url: str | None) -> bool:
    """True for a URL this module hands out (loopback). Callers that build
    egress allow-lists from a device's cdp_url must NOT add this host: the
    server itself dials it, never a sandbox."""
    from urllib.parse import urlparse
    try:
        host = (urlparse(str(url or "")).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def snapshot() -> list[dict[str, Any]]:
    """Diagnostics (no tokens)."""
    with _LOCK:
        items = list(_RELAYS.values())
    return [{"device_id": r.device_id, "owner": r.owner, "port": r.port,
             "streams": len(r.streams), "connected_at": r.connected_at,
             "last_rx": r.last_rx} for r in items]


# ---------------------------------------------------------------------------
# The WebSocket endpoint body (Starlette), called from the route.

def _bearer(value: str | None) -> str:
    v = str(value or "").strip()
    return v[7:].strip() if v.lower().startswith("bearer ") else ""


async def serve(ws, auth_device, on_down=None) -> None:
    """Run one device's relay for the life of its WebSocket.

    ``auth_device(secret) -> ident | None`` is the heartbeat's own device
    authentication (paired token or legacy env secret). ``on_down(ident,
    url)`` is called (in a thread) when the relay goes away, so the stored
    endpoint stops being advertised at once instead of at the next beat. The
    UP side needs no hook: the app beats immediately after it connects, and
    the beat publishes :func:`url_for`.
    """
    secret = _bearer(ws.headers.get("authorization"))
    ident = auth_device(secret) if secret else None
    if ident is None:
        # Refused before accept: the client sees an HTTP 403 on the upgrade,
        # never a relay.
        await ws.close(code=4401)
        return
    token = str(ws.headers.get("x-neo-cdp-token") or "").strip()[:512] or None
    await ws.accept()

    async def _send(b: bytes) -> None:
        await ws.send_bytes(b)

    async def _close() -> None:
        try:
            await ws.close()
        except Exception:  # noqa: BLE001
            pass

    relay = DeviceRelay(str(ident["device_id"]), str(ident.get("owner") or ""),
                        _send, _close, cdp_token=token)
    await relay.start()
    old = _register(relay)
    if old is not None:
        await old.close("replaced by a newer connection")
    log.info("cdp relay up: device=%s owner=%s port=%s",
             relay.device_id, relay.owner, relay.port)

    async def _watchdog() -> None:
        while not relay.closed:
            await asyncio.sleep(15)
            if relay.idle_dead():
                await relay.close("idle")
                return

    dog = asyncio.create_task(_watchdog())
    try:
        while not relay.closed:
            msg = await ws.receive()
            kind = msg.get("type")
            if kind == "websocket.disconnect":
                break
            data = msg.get("bytes")
            if data is not None:
                await relay.on_message(data)
    except Exception:  # noqa: BLE001 — a dropped socket is the normal end
        pass
    finally:
        dog.cancel()
        url = relay.url
        await relay.close("disconnected")
        if on_down and url and get(relay.device_id) is None:
            try:
                await asyncio.to_thread(on_down, ident, url)
            except Exception:  # noqa: BLE001
                log.warning("cdp relay presence clear failed", exc_info=True)
