"""The home VM's realtime link: one WebSocket from the agent in the VM.

WHY (Avery: "VM needs to always be able to see what's on
the full screen and respond in realtime controlling mouse and keyboard").
Every VM step used to be one command on Neo Desktop's remote terminal:
enqueue a row in state.db, wait for the desktop's long-poll, ``limactl
shell`` into the VM, report, poll. That is seconds per click, and a
device_commands write per action is what locked the database.

Now ``home_vm_assets/vm_agent.py`` runs inside the VM (a systemd user unit)
and keeps ONE outbound WSS to ``/ws/homevm/agent``. It runs xdotool and
ImageMagick on the VM's display locally, so a step is a single WebSocket
round trip, and nothing per action touches a database.

PROCESSES. The WebSocket lands in neo-web, but VM steps are also taken by the
session worker (pilots, app runs). So, as with the CDP relay, each connected
agent gets a LOOPBACK door on an ephemeral port. Its port and a random door
token go in ``<web data>/homevm_links/<device>.json`` (mode 600, in a 750
directory turn users cannot read). That file is written once per connection,
never per action. ``call()`` is the client any process uses: it reads the
file, opens the door, sends one JSON line and reads the answer.

AUTH. The agent presents a per-VM token minted by ``mint()`` (the owner's
``HomeVM.install_agent``). Only its SHA-256 is kept, in
``homevm_agent_tokens.json``. The device's own bridge secret never enters the
VM, so a compromised VM cannot impersonate the Mac.

FALLBACK. ``call()`` raises ``LinkUnavailable`` when no agent is connected
(not installed, Mac asleep, reconnecting). ``HomeVM`` then takes the old
terminal path, which stays as the fallback only.

Door protocol (TCP, loopback): request ``{"t", "op", "args", "timeout"}\\n``;
answer ``{"ok", "step", "msg", "n"}\\n`` and then ``n`` bytes (a shot's JPEG),
or ``{"ok": false, "err": "not_connected"|"timeout"|"bad_token"|...}``.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

AGENT_PATH = "/ws/homevm/agent"
OPS = ("shot", "click", "drag", "move", "mdown", "mup", "where", "type",
       "key", "scroll", "open", "health")
IDLE_DEAD_SECS = 60.0         # the agent pings every 15s
MAX_TIMEOUT = 330.0           # a 4000-char type at 45ms/char is ~180s
DOOR_HOST = "127.0.0.1"
_SAFE_ID = re.compile(r"[^A-Za-z0-9_.-]")


class LinkUnavailable(RuntimeError):
    """No agent is connected for this device: use the terminal path."""


class LinkTimeout(RuntimeError):
    """The request reached the agent, but no answer came in time."""


# ---------------------------------------------------------------------------
# files (written on mint and on connect, never per action)

def _data_dir() -> Path:
    override = os.environ.get("NEO_HOMEVM_LINK_DIR", "").strip()
    if override:
        return Path(override)
    from neo.core import paths
    return paths.web_data_dir()


def _tokens_file() -> Path:
    return _data_dir() / "homevm_agent_tokens.json"


def _link_file(device_id: str) -> Path:
    return _data_dir() / "homevm_links" / (_SAFE_ID.sub("_", device_id) + ".json")


def _write_private(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


_TOK_LOCK = threading.Lock()


def mint(device_id: str, owner: str) -> str:
    """A fresh agent token for ``device_id`` (replaces any earlier one).
    Returned once; only its hash is stored."""
    token = secrets.token_urlsafe(32)
    with _TOK_LOCK:
        rows = _read_json(_tokens_file()) or {}
        rows[device_id] = {"sha256": hashlib.sha256(token.encode()).hexdigest(),
                           "owner": (owner or "").strip().lower(),
                           "minted_at": int(time.time())}
        _write_private(_tokens_file(), rows)
    return token


def revoke(device_id: str) -> bool:
    with _TOK_LOCK:
        rows = _read_json(_tokens_file()) or {}
        gone = rows.pop(device_id, None) is not None
        if gone:
            _write_private(_tokens_file(), rows)
    return gone


def identify(token: str) -> dict | None:
    """``{"device_id", "owner"}`` for a valid agent token, else None."""
    if not token:
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    for device_id, row in (_read_json(_tokens_file()) or {}).items():
        if isinstance(row, dict) and hmac.compare_digest(digest, row.get("sha256") or ""):
            return {"device_id": device_id, "owner": row.get("owner") or ""}
    return None


def agent_url() -> str:
    """The wss:// URL the agent dials: this instance's public origin."""
    from neo.core import org_config
    base = (org_config.public_base_url() or "").rstrip("/")
    if not base.startswith(("https://", "http://")):
        raise RuntimeError("no public URL is configured (VULCAN_PUBLIC_URL)")
    return "ws" + base[4:] + AGENT_PATH


# ---------------------------------------------------------------------------
# the server side (neo-web): one AgentLink per connected VM

class AgentLink:
    """One VM agent: its WebSocket, its loopback door, its pending requests.
    ``send_text(str)`` / ``close_ws()`` are async callables (testable without
    Starlette)."""

    def __init__(self, device_id: str, owner: str, send_text, close_ws):
        self.device_id, self.owner = device_id, owner
        self._send_text, self._close_ws = send_text, close_ws
        self.door_token = secrets.token_urlsafe(24)
        self.port = 0
        self.server: asyncio.base_events.Server | None = None
        self.pending: dict[int, asyncio.Future] = {}
        self._next = 1
        self.screen: list | None = None
        self.version = ""
        self.connected_at = self.last_rx = time.time()
        self.closed = False

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._on_door, DOOR_HOST, 0)
        self.port = self.server.sockets[0].getsockname()[1]
        self._publish()

    def _publish(self) -> None:
        try:
            _write_private(_link_file(self.device_id), {
                "port": self.port, "token": self.door_token, "pid": os.getpid(),
                "connected_at": self.connected_at, "screen": self.screen,
                "version": self.version})
        except OSError:
            log.warning("home_vm link: cannot write link file", exc_info=True)

    # -- requests ------------------------------------------------------------
    async def request(self, op: str, args: list, timeout: float) -> tuple[dict, bytes]:
        if self.closed:
            raise LinkUnavailable("agent disconnected")
        rid = self._next
        self._next = (self._next % 0x7FFFFFFF) + 1
        fut = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        try:
            try:
                await self._send_text(json.dumps({"id": rid, "op": op, "args": args}))
            except Exception as e:  # noqa: BLE001 - nothing reached the VM
                raise LinkUnavailable(f"agent send failed: {type(e).__name__}") from None
            try:
                return await asyncio.wait_for(fut, timeout)
            except asyncio.TimeoutError:
                raise LinkTimeout(f"{op}: no answer in {timeout:.0f}s") from None
        finally:
            self.pending.pop(rid, None)

    def _resolve(self, rid: int, value: tuple[dict, bytes]) -> None:
        fut = self.pending.get(rid)
        if fut is not None and not fut.done():
            fut.set_result(value)

    async def on_text(self, text: str) -> None:
        self.last_rx = time.time()
        try:
            msg = json.loads(text)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        if "ping" in msg:
            await self._send_text(json.dumps({"pong": msg.get("ping")}))
            return
        if msg.get("hello"):
            self.screen = msg.get("screen") if isinstance(msg.get("screen"), list) else None
            self.version = str(msg.get("version") or "")[:20]
            self._publish()
            return
        if "id" in msg:
            self._resolve(int(msg["id"]), ({"ok": bool(msg.get("ok")),
                                            "step": str(msg.get("step") or "")[:40],
                                            "msg": str(msg.get("msg") or "")[:600]}, b""))

    async def on_bytes(self, data: bytes) -> None:
        self.last_rx = time.time()
        if len(data) >= 5 and data[0] == 1:
            rid = struct.unpack(">I", data[1:5])[0]
            jpeg = bytes(data[5:])
            self._resolve(rid, ({"ok": True, "step": "shot",
                                 "msg": f"{len(jpeg)} bytes"}, jpeg))

    # -- the loopback door ---------------------------------------------------
    async def _on_door(self, reader: asyncio.StreamReader,
                       writer: asyncio.StreamWriter) -> None:
        try:
            line = await asyncio.wait_for(reader.readline(), 5)
            try:
                req = json.loads(line[:65536] or b"{}")
            except ValueError:
                req = {}
            if not isinstance(req, dict) or not hmac.compare_digest(
                    str(req.get("t") or ""), self.door_token):
                hdr, data = {"ok": False, "err": "bad_token"}, b""
            elif str(req.get("op")) not in OPS:
                hdr, data = {"ok": False, "err": "bad_op"}, b""
            else:
                args = req.get("args") if isinstance(req.get("args"), list) else []
                args = [str(a)[:8000] for a in args[:24]]
                timeout = max(1.0, min(MAX_TIMEOUT, float(req.get("timeout") or 60)))
                try:
                    hdr, data = await self.request(str(req["op"]), args, timeout)
                except LinkTimeout:
                    hdr, data = {"ok": False, "err": "timeout"}, b""
                except LinkUnavailable:
                    hdr, data = {"ok": False, "err": "not_connected"}, b""
            hdr = dict(hdr, n=len(data))
            writer.write(json.dumps(hdr).encode() + b"\n" + data)
            await writer.drain()
        except Exception:  # noqa: BLE001 - a caller that hung up
            pass
        finally:
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    def idle_dead(self, now: float | None = None) -> bool:
        return ((now or time.time()) - self.last_rx) > IDLE_DEAD_SECS

    async def close(self, why: str = "") -> None:
        if self.closed:
            return
        self.closed = True
        _unregister(self)
        for fut in list(self.pending.values()):
            if not fut.done():
                # Sent but unanswered: the step may have happened, so this is
                # a timeout (never silently retried), not "unavailable".
                fut.set_exception(LinkTimeout("agent disconnected mid-request"))
        if self.server is not None:
            self.server.close()
        info = _read_json(_link_file(self.device_id)) or {}
        if info.get("token") == self.door_token:
            try:
                _link_file(self.device_id).unlink()
            except OSError:
                pass
        try:
            await self._close_ws()
        except Exception:  # noqa: BLE001
            pass
        log.info("home_vm agent down: device=%s why=%s", self.device_id, why or "-")


_LOCK = threading.Lock()
_LINKS: dict[str, AgentLink] = {}


def _register(link: AgentLink) -> AgentLink | None:
    with _LOCK:
        old = _LINKS.get(link.device_id)
        _LINKS[link.device_id] = link
    return old if old is not link else None


def _unregister(link: AgentLink) -> None:
    with _LOCK:
        if _LINKS.get(link.device_id) is link:
            del _LINKS[link.device_id]


def snapshot() -> list[dict[str, Any]]:
    with _LOCK:
        items = list(_LINKS.values())
    return [{"device_id": x.device_id, "owner": x.owner, "port": x.port,
             "screen": x.screen, "version": x.version, "pending": len(x.pending),
             "connected_at": x.connected_at, "last_rx": x.last_rx} for x in items]


def _bearer(value: str | None) -> str:
    v = str(value or "").strip()
    return v[7:].strip() if v.lower().startswith("bearer ") else ""


async def serve(ws) -> None:
    """The ``/ws/homevm/agent`` endpoint body (Starlette WebSocket)."""
    ident = identify(_bearer(ws.headers.get("authorization")))
    if ident is None:
        await ws.close(code=4401)
        return
    await ws.accept()

    async def _send(s: str) -> None:
        await ws.send_text(s)

    async def _close() -> None:
        try:
            await ws.close()
        except Exception:  # noqa: BLE001
            pass

    link = AgentLink(ident["device_id"], ident["owner"], _send, _close)
    await link.start()
    old = _register(link)
    if old is not None:
        await old.close("replaced by a newer connection")
    log.info("home_vm agent up: device=%s door=%s", link.device_id, link.port)

    async def _watchdog() -> None:
        while not link.closed:
            await asyncio.sleep(15)
            if link.idle_dead():
                await link.close("idle")
                return

    dog = asyncio.create_task(_watchdog())
    try:
        while not link.closed:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            if msg.get("text") is not None:
                await link.on_text(msg["text"])
            elif msg.get("bytes") is not None:
                await link.on_bytes(msg["bytes"])
    except Exception:  # noqa: BLE001 - a dropped socket is the normal end
        pass
    finally:
        dog.cancel()
        await link.close("disconnected")


# ---------------------------------------------------------------------------
# the client side (any process running as the service user)

def link_info(device_id: str) -> dict | None:
    info = _read_json(_link_file(device_id))
    return info if isinstance(info, dict) and info.get("port") and info.get("token") else None


def call(device_id: str, op: str, args: list, timeout: float = 60.0) -> tuple[dict, bytes]:
    """One verb over the link: ``(header, payload)``. Raises
    ``LinkUnavailable`` (nothing was sent to the VM: safe to fall back) or
    ``LinkTimeout`` (it was sent and did not answer)."""
    info = link_info(device_id)
    if info is None:
        raise LinkUnavailable("no agent link")
    try:
        s = socket.create_connection((DOOR_HOST, int(info["port"])), timeout=2)
    except OSError as e:
        raise LinkUnavailable(f"door closed: {e}") from None
    try:
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.settimeout(timeout + 5)
        s.sendall(json.dumps({"t": info["token"], "op": op, "args": list(args),
                              "timeout": timeout}).encode() + b"\n")
        f = s.makefile("rb")
        line = f.readline(65536)
        if not line:
            raise LinkUnavailable("door hung up")
        hdr = json.loads(line)
        n = int(hdr.pop("n", 0) or 0)
        data = f.read(n) if n else b""
        if len(data) != n:
            raise LinkTimeout(f"{op}: short read ({len(data)}/{n})")
    except socket.timeout:
        raise LinkTimeout(f"{op}: no answer in {timeout:.0f}s") from None
    except ValueError:
        raise LinkUnavailable("door spoke garbage") from None
    finally:
        s.close()
    err = hdr.get("err")
    if err == "timeout":
        raise LinkTimeout(f"{op}: no answer in {timeout:.0f}s")
    if err:
        raise LinkUnavailable(str(err))
    return hdr, data
