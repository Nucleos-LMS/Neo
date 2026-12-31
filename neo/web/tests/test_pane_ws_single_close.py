"""A relay disconnect closes the pane socket ONCE.

Since an earlier change ``_watch_disconnect`` fired ``ws.close()`` in a bare
``ensure_future`` when the bridge browser dropped; the socket was usually
already closed (client gone, or the session teardown closing it), so uvicorn
raised ``RuntimeError: Unexpected ASGI message 'websocket.close', after
sending 'websocket.close'`` and asyncio logged "Task exception was never
retrieved" -- 66 times in the prod journal.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from starlette.websockets import WebSocketState

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT.parent.parent))

from neo.web.routes import browser_session as bs  # noqa: E402


class _Browser:
    def __init__(self):
        self.cb = None

    def on(self, ev, cb):
        assert ev == "disconnected"
        self.cb = cb


class _WS:
    """uvicorn's behaviour: a second close (or a close after the client
    left) raises RuntimeError."""

    def __init__(self, gone=False):
        self.closes = 0
        self.application_state = WebSocketState.CONNECTED
        self.client_state = WebSocketState.CONNECTED
        self._gone = gone

    async def close(self, *a, **k):
        self.closes += 1
        if self._gone or self.closes > 1:
            raise RuntimeError("Unexpected ASGI message 'websocket.close', after "
                               "sending 'websocket.close' or response already completed.")
        self.application_state = WebSocketState.DISCONNECTED


def _run(coro_fn):
    loop = asyncio.new_event_loop()
    errors: list = []
    loop.set_exception_handler(lambda _l, ctx: errors.append(ctx))
    try:
        loop.run_until_complete(coro_fn())
        # Let any fire-and-forget close finish and be collected.
        loop.run_until_complete(asyncio.sleep(0.05))
    finally:
        loop.close()
    import gc
    gc.collect()
    return errors


def test_disconnect_then_teardown_closes_once_without_error():
    ws, br = _WS(), _Browser()

    async def go():
        bs._watch_disconnect(br, ws, 4281, "paired-air")
        br.cb()
        await asyncio.sleep(0.01)
        await bs._close_ws_once(ws)  # the session teardown

    errors = _run(go)
    assert errors == [], errors
    assert ws.closes == 1


def test_disconnect_after_the_client_left_raises_nothing():
    ws, br = _WS(gone=True), _Browser()

    async def go():
        bs._watch_disconnect(br, ws, 4281, "paired-air")
        br.cb()
        await asyncio.sleep(0.01)

    errors = _run(go)
    assert errors == [], errors


def test_close_once_is_idempotent_and_skips_a_closed_socket():
    ws = _WS()

    async def go():
        await bs._close_ws_once(ws)
        await bs._close_ws_once(ws)
        ws2 = _WS()
        ws2.application_state = WebSocketState.DISCONNECTED
        await bs._close_ws_once(ws2)
        assert ws2.closes == 0

    assert _run(go) == []
    assert ws.closes == 1


class _SlowWS(_WS):
    """starlette flips ``application_state`` only AFTER the close message is
    sent, so two closers racing both still see CONNECTED."""

    async def close(self, *a, **k):
        self.closes += 1
        await asyncio.sleep(0)
        if self.closes > 1:
            raise RuntimeError("Unexpected ASGI message 'websocket.close'")
        self.application_state = WebSocketState.DISCONNECTED


def test_racing_disconnect_and_teardown_send_one_close():
    ws = _SlowWS()

    async def go():
        await asyncio.gather(bs._close_ws_once(ws), bs._close_ws_once(ws))

    errors = _run(go)
    assert errors == [], errors
    assert ws.closes == 1
