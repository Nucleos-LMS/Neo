"""Copy OUT of the pane reaches the viewer's device.

Someone driving the pane from a phone expects a copy made in it to land on that
phone's clipboard.
A page's Copy button wrote to the clipboard of the machine the browser runs
on, never the phone. The session now forwards what the page copies to the
viewer's socket as {"t": "clipboard", "text": ...}.

Real Chromium (``_run_session``) on a local page; only the human's socket is
faked.
"""
import asyncio
import http.server
import json
import pathlib
import sys
import threading

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from fastapi import WebSocketDisconnect  # noqa: E402

from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.chromium_wait import READY_WAIT_S

REQ = "owner@example.com"
TASK = 4006
SECRET = "xoxb-test-0000-copy-out"
# Two buttons filling the top of the page: the async Clipboard API (Slack's
# Copy) and the legacy execCommand('copy') over a selected textarea.
PAGE = (
    b'<html><head><title>Tokens</title><style>body{margin:0}'
    b'button{position:absolute;left:0;width:100%;height:45vh;font-size:40px}'
    b'#a{top:0}#b{top:50vh}#t{position:absolute;top:96vh;opacity:0.01}</style></head><body>'
    b'<button id="a" onclick="navigator.clipboard.writeText(\'' + SECRET.encode() + b'\')'
    b'.then(()=>document.title=\'ok\',()=>document.title=\'rejected\')">Copy</button>'
    b'<textarea id="t">legacy-' + SECRET.encode() + b'</textarea>'
    b'<button id="b" onclick="const t=document.getElementById(\'t\');t.focus();t.select();'
    b'document.execCommand(\'copy\')">Copy legacy</button>'
    b'</body></html>')


class _PaneWS:
    def __init__(self):
        self.q: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self.events: dict[str, asyncio.Event] = {}

    def ev(self, t):
        return self.events.setdefault(t, asyncio.Event())

    async def send_text(self, text):
        m = json.loads(text)
        if m.get("t") != "frame":
            self.sent.append(m)
        self.ev(m.get("t")).set()

    async def receive_text(self):
        item = await self.q.get()
        if item is None:
            raise WebSocketDisconnect(code=1001)
        return json.dumps(item)

    async def close(self):
        self.q.put_nowait(None)

    def all(self, t):
        return [m for m in self.sent if m.get("t") == t]


@pytest.fixture
def site():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(PAGE)

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture
def quiet(monkeypatch):
    pytest.importorskip("playwright.async_api")
    monkeypatch.setattr(bs, "_host_is_internal", lambda h: False)
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setattr(bs, "_PROBE_INTERVAL_S", 30)
    bs._PANE_DRIVERS.clear()
    bs._PARKED.clear()
    bs._LIVE_PANES.clear()


def _run(site, body):
    async def go():
        pane = _PaneWS()
        sess = asyncio.create_task(bs._run_session(
            pane, bs.WEB_PLATFORM, None, TASK, requester=REQ, start_url=site + "/"))
        try:
            try:
                await asyncio.wait_for(pane.ev("ready").wait(), READY_WAIT_S)
            except asyncio.TimeoutError:
                pytest.skip("chromium unavailable")
            await body(pane)
        finally:
            pane.q.put_nowait({"t": "close"})
            try:
                await asyncio.wait_for(sess, 30)
            except Exception:  # noqa: BLE001
                sess.cancel()
    asyncio.run(go())


async def _tap(pane, ny):
    pane.ev("clipboard").clear()
    for a in ("move", "down", "up"):
        pane.q.put_nowait({"t": "m", "a": a, "nx": 0.5, "ny": ny})
    await asyncio.wait_for(pane.ev("clipboard").wait(), 10)
    return pane.all("clipboard")[-1]


def test_a_copy_button_reaches_the_viewer(site, quiet):
    async def body(pane):
        m = await _tap(pane, 0.2)
        assert m == {"t": "clipboard", "text": SECRET}
    _run(site, body)


def test_legacy_exec_command_copy_reaches_the_viewer(site, quiet):
    async def body(pane):
        m = await _tap(pane, 0.7)
        assert m["text"] == "legacy-" + SECRET
    _run(site, body)


def test_copy_message_only_for_our_binding():
    assert bs._copy_message({"name": "other", "payload": "x"}) is None
    assert bs._copy_message({"name": bs._COPY_BINDING, "payload": ""}) is None
    assert bs._copy_message({"name": bs._COPY_BINDING, "payload": 5}) is None
    big = "a" * (bs._COPY_MAX + 10)
    assert len(bs._copy_message({"name": bs._COPY_BINDING, "payload": big})["text"]) == bs._COPY_MAX


def test_copied_text_is_never_logged(site, quiet, caplog):
    caplog.set_level("DEBUG")

    async def body(pane):
        await _tap(pane, 0.2)
    _run(site, body)
    assert SECRET not in caplog.text
