"""Live (streaming) speech-to-text for the web composer and hands-free mode.

Avery: while you talk, the words must stream into the message box
the way they do in the Claude app — proof it is listening, editable as it
goes, and not lost if capture dies halfway. ``transcribe.py`` (Deepgram
prerecorded) only ever saw the clip after you stopped; it stays as the
fallback.

Shape: the browser opens ``/api/transcribe/live`` (session-gated, see
routes/api.py), streams MediaRecorder chunks as BINARY frames, and sends one
TEXT frame ``{"type": "stop"}`` when the take ends. This module relays the
bytes to Deepgram's live endpoint and relays back:

    {"type": "ready"}                      upstream is connected
    {"type": "interim", "text": "..."}     a guess that may still change
    {"type": "final",   "text": "..."}     committed text for a stretch of audio
    {"type": "done"}                       every final for the take was sent
    {"type": "error",   "error": "..."}    stt_unconfigured | stt_failed
                                           | too_many (route: per-user cap)

then closes. The browser never sees the Deepgram key and never talks to
Deepgram directly.

Deepgram detects the container (webm/opus, mp4) from the first chunk, so a
fresh MediaRecorder per connection is all the client has to guarantee.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from typing import Any, Awaitable, Callable

from . import transcribe

log = logging.getLogger(__name__)

_LIVE_URL = (
    "wss://api.deepgram.com/v1/listen"
    "?model=nova-3&smart_format=true&punctuate=true&interim_results=true"
)

# Hard ceilings so one socket can never run up an unbounded bill or hold a
# task forever: the composer caps a take at 300s; give it headroom.
MAX_SECONDS = 330
MAX_BYTES = 40 * 1024 * 1024
# After "stop", how long to wait for Deepgram's last finals before giving up.
FLUSH_TIMEOUT = 5.0

# Per-USER cap on simultaneous live sockets (voice design, P5 /
# gap G9). The ceilings above bound one socket; nothing bounded how many a
# misbehaving client could hold open, each one a metered Deepgram stream.
# Two covers the honest overlap — a page reload whose stale socket hasn't
# closed yet, or one take still flushing its last finals while the next one
# opens. A third is refused with ``too_many``; the client treats that like any
# live failure and transcribes the clip it kept (prerecorded fallback), so
# nothing said is lost. Process-local: the web app serves from one process.
MAX_LIVE_PER_USER = 2
_live: dict[str, int] = {}
_live_lock = threading.Lock()


def acquire_slot(user: str) -> bool:
    """Take one of ``user``'s live-socket slots. False = at the cap; the caller
    must refuse the socket and must NOT call ``release_slot``."""
    key = (user or "").strip().lower()
    with _live_lock:
        n = _live.get(key, 0)
        if n >= MAX_LIVE_PER_USER:
            return False
        _live[key] = n + 1
        return True


def release_slot(user: str) -> None:
    """Give back a slot taken by ``acquire_slot`` (once per successful take)."""
    key = (user or "").strip().lower()
    with _live_lock:
        n = _live.get(key, 0) - 1
        if n > 0:
            _live[key] = n
        else:
            _live.pop(key, None)


def live_count(user: str) -> int:
    with _live_lock:
        return _live.get((user or "").strip().lower(), 0)


def parse_result(raw: str | bytes) -> dict[str, str] | None:
    """One Deepgram live message → ``{"type": interim|final, "text"}`` or None.

    Only ``Results`` messages carry words; Metadata / SpeechStarted /
    UtteranceEnd are ignored. An empty final still matters to nobody, so it is
    dropped too (Deepgram sends one per silent stretch)."""
    try:
        msg = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(msg, dict) or msg.get("type") != "Results":
        return None
    try:
        text = (msg["channel"]["alternatives"][0]["transcript"] or "").strip()
    except (KeyError, IndexError, TypeError):
        return None
    final = bool(msg.get("is_final"))
    if not text and final:
        return None
    return {"type": "final" if final else "interim", "text": text}


async def _default_connect(url: str, key: str):
    """Open the upstream socket. Split out so tests inject a fake."""
    try:
        from websockets.asyncio.client import connect  # websockets >= 13
        return await connect(url, additional_headers={"Authorization": f"Token {key}"},
                             max_size=2 ** 22, open_timeout=10)
    except ImportError:  # pragma: no cover — older websockets
        import websockets
        return await websockets.connect(url, extra_headers={"Authorization": f"Token {key}"},
                                        max_size=2 ** 22, open_timeout=10)


ConnectFn = Callable[[str, str], Awaitable[Any]]


async def relay(ws, connect: ConnectFn | None = None,
                key_fn: Callable[[], str | None] | None = None) -> None:
    """Run one live take over an ACCEPTED Starlette WebSocket ``ws``.

    Never raises; every exit path tries to tell the browser why, so the client
    can fall back to the prerecorded path with the clip it kept."""
    connect = connect or _default_connect
    key = (key_fn or transcribe._deepgram_key)()

    async def send(obj: dict) -> None:
        try:
            await ws.send_text(json.dumps(obj))
        except Exception:  # noqa: BLE001 — the browser left; nothing to tell
            pass

    if not key:
        await send({"type": "error", "error": "stt_unconfigured"})
        await _close(ws)
        return
    try:
        upstream = await connect(_LIVE_URL, key)
    except Exception as e:  # noqa: BLE001
        # Log the CLASS only: an exception string can echo request headers.
        log.warning("live stt: upstream connect failed (%s)", type(e).__name__)
        await send({"type": "error", "error": "stt_failed"})
        await _close(ws)
        return
    await send({"type": "ready"})

    stopped = asyncio.Event()
    state = {"bytes": 0}

    async def pump_in() -> None:
        """Browser → Deepgram. Ends on stop, disconnect, or a ceiling."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + MAX_SECONDS
        try:
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    msg = await asyncio.wait_for(ws.receive(), timeout=remaining)
                except asyncio.TimeoutError:
                    break
                if msg.get("type") == "websocket.disconnect":
                    break
                data = msg.get("bytes")
                if data:
                    state["bytes"] += len(data)
                    if state["bytes"] > MAX_BYTES:
                        break
                    await upstream.send(data)
                    continue
                text = msg.get("text")
                if text:
                    try:
                        ctl = json.loads(text)
                    except ValueError:
                        ctl = {}
                    if isinstance(ctl, dict) and ctl.get("type") == "stop":
                        break
        except Exception as e:  # noqa: BLE001
            log.info("live stt: browser side ended (%s)", type(e).__name__)
        finally:
            stopped.set()
            try:
                # Deepgram flushes every pending final, then closes its side.
                await upstream.send(json.dumps({"type": "CloseStream"}))
            except Exception:  # noqa: BLE001
                pass

    async def pump_out() -> bool:
        """Deepgram → browser. True when upstream closed cleanly."""
        try:
            async for raw in upstream:
                if isinstance(raw, (bytes, bytearray)):
                    continue
                res = parse_result(raw)
                if res:
                    await send(res)
            return True
        except Exception as e:  # noqa: BLE001
            log.info("live stt: upstream ended (%s)", type(e).__name__)
            return False

    in_task = asyncio.create_task(pump_in())
    out_task = asyncio.create_task(pump_out())
    clean = False
    try:
        done, _ = await asyncio.wait({in_task, out_task},
                                     return_when=asyncio.FIRST_COMPLETED)
        if out_task in done and not stopped.is_set():
            # Upstream died mid-take: the browser keeps its clip and falls back.
            clean = False
            in_task.cancel()
        else:
            try:
                clean = await asyncio.wait_for(out_task, timeout=FLUSH_TIMEOUT)
            except asyncio.TimeoutError:
                clean = False
    finally:
        for t in (in_task, out_task):
            if not t.done():
                t.cancel()
        await asyncio.gather(in_task, out_task, return_exceptions=True)
        try:
            await upstream.close()
        except Exception:  # noqa: BLE001
            pass
    await send({"type": "done"} if clean else {"type": "error", "error": "stt_failed"})
    await _close(ws)


async def _close(ws) -> None:
    try:
        await ws.close()
    except Exception:  # noqa: BLE001
        pass
