"""The keyboard covers the pane: lift the focused field into view.

On a tablet or phone the keyboard can cover the field being typed in. The remote page's viewport is full height, so
a field low on the page sits behind the phone keyboard. After a tap, the
client sends {"t":"reveal","vis":<fraction of the remote viewport still
visible>} and the server scrolls the focused field into the top third of that
band — adding a temporary spacer when the page is too short to scroll.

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
TASK = 3895
FIELD_TOP_VH = 0.85
# A SHORT page (no scroll room): the field sits at 85% of the viewport, i.e.
# right where an iPad keyboard covers it.
PAGE = (b'<html><head><title>Ship to</title><style>body{margin:0;height:100vh}'
        b'#zip{position:absolute;left:10px;top:85vh;width:300px;height:40px}</style>'
        b'</head><body><h1>Ship to</h1><input id="zip" name="zip"></body></html>')

# A TALL page: plenty of scroll room, so no spacer is needed.
TALL = PAGE.replace(b"height:100vh", b"height:300vh")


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

    def last(self, t):
        return [m for m in self.sent if m.get("t") == t][-1]


@pytest.fixture
def site():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(TALL if self.path.startswith("/tall") else PAGE)

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def _run(site, body, path="/ship"):
    async def go():
        pane = _PaneWS()
        sess = asyncio.create_task(bs._run_session(
            pane, bs.WEB_PLATFORM, None, TASK, requester=REQ, start_url=site + path))
        try:
            try:
                await asyncio.wait_for(pane.ev("ready").wait(), READY_WAIT_S)
            except asyncio.TimeoutError:
                pytest.skip("chromium unavailable")
            await body(pane)
        finally:
            pane.q.put_nowait({"t": "close"})
            done, _ = await asyncio.wait({sess}, timeout=3)
            if not done:
                # The X while Neo holds the wheel only detaches the viewer;
                # ending the session is the explicit stop.
                await bs.close_pane(TASK, REQ)
            try:
                await asyncio.wait_for(sess, 30)
            except Exception:  # noqa: BLE001
                sess.cancel()
    asyncio.run(go())


async def _tap_field(pane):
    nx = 60 / bs.VIEWPORT_W
    ny = FIELD_TOP_VH + 20 / bs.VIEWPORT_H
    pane.ev("kb").clear()
    for a in ("move", "down", "up"):
        pane.q.put_nowait({"t": "m", "a": a, "nx": nx, "ny": ny})
    await asyncio.wait_for(pane.ev("kb").wait(), 10)
    assert pane.last("kb")["on"] is True   # the tap focused the field


async def _reveal(pane, vis):
    pane.ev("revealed").clear()
    pane.q.put_nowait({"t": "reveal", "vis": vis})
    await asyncio.wait_for(pane.ev("revealed").wait(), 10)
    return pane.last("revealed")


@pytest.fixture
def quiet(monkeypatch):
    pytest.importorskip("playwright.async_api")
    monkeypatch.setattr(bs, "_host_is_internal", lambda h: False)
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setattr(bs, "_PROBE_INTERVAL_S", 30)
    bs._PANE_DRIVERS.clear()
    bs._PARKED.clear()
    bs._LIVE_PANES.clear()


def test_a_field_behind_the_keyboard_rises_into_the_top_third(site, quiet):
    async def body(pane):
        await _tap_field(pane)
        # iPad landscape keyboard: ~45% of the frame still visible.
        vis = 0.45
        r = await _reveal(pane, vis)
        band = bs.VIEWPORT_H * vis
        assert r["moved"] is True, r
        assert 0 <= r["top"] <= band / 3, (r, band)
        # Already in place: a second reveal is a no-op, not a jump.
        r2 = await _reveal(pane, vis)
        assert r2["moved"] is False and 0 <= r2["top"] <= band / 3, r2
        # Done typing drops the spacer: the short page snaps back, so the
        # field is low again and the next reveal has to lift it again.
        pane.q.put_nowait({"t": "kb_done"})
        r3 = await _reveal(pane, vis)
        assert r3["moved"] is True, r3
    _run(site, body)


def test_a_tall_page_just_scrolls_to_the_target_line(site, quiet):
    async def body(pane):
        await _tap_field(pane)
        vis = 0.5
        r = await _reveal(pane, vis)
        band = bs.VIEWPORT_H * vis
        assert r["moved"] is True and r["spacer"] is False, r
        # the field's top lands ~12% into the visible band, not flush at 0
        assert abs(r["top"] - round(band * 0.12)) <= 2, (r, band)
    _run(site, body, "/tall")


def test_reveal_is_ignored_while_neo_drives(site, quiet):
    async def body(pane):
        await _tap_field(pane)
        pane.q.put_nowait({"t": "control", "who": "neo"})
        await asyncio.wait_for(pane.ev("control").wait(), 10)
        pane.ev("revealed").clear()
        pane.q.put_nowait({"t": "reveal", "vis": 0.4})
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(pane.ev("revealed").wait(), 1.5)
    _run(site, body)


# FOCUS SCROLL: a phone tap's "up" carries ``vis``; the server
# lifts the focused field on its own, with no {"t":"reveal"} from the phone.
async def _tap(pane, ny, vis=None):
    nx = 60 / bs.VIEWPORT_W
    pane.ev("kb").clear()
    pane.ev("revealed").clear()
    for a in ("move", "down", "up"):
        m = {"t": "m", "a": a, "nx": nx, "ny": ny}
        if a == "up" and vis is not None:
            m["vis"] = vis
        pane.q.put_nowait(m)
    await asyncio.wait_for(pane.ev("kb").wait(), 10)
    return pane.last("kb")["on"]


def test_a_phone_tap_on_a_low_field_lifts_it_without_a_reveal(site, quiet):
    async def body(pane):
        vis = 0.5
        assert await _tap(pane, FIELD_TOP_VH + 20 / bs.VIEWPORT_H, vis) is True
        await asyncio.wait_for(pane.ev("revealed").wait(), 10)
        r = pane.last("revealed")
        band = bs.VIEWPORT_H * vis
        assert r.get("auto") is True and r["moved"] is True, r
        assert 0 <= r["top"] <= band / 3, (r, band)
    _run(site, body, "/tall")


def test_a_desktop_click_never_scrolls_the_page(site, quiet):
    async def body(pane):
        # No vis on the "up": a mouse click. The field takes focus, the page
        # stays put.
        assert await _tap(pane, FIELD_TOP_VH + 20 / bs.VIEWPORT_H) is True
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(pane.ev("revealed").wait(), 1.5)
    _run(site, body, "/tall")


def test_a_tap_on_plain_text_does_not_scroll(site, quiet):
    async def body(pane):
        # The heading is not editable: no keyboard, no lift.
        assert await _tap(pane, 30 / bs.VIEWPORT_H, 0.5) is False
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(pane.ev("revealed").wait(), 1.5)
    _run(site, body, "/tall")


@pytest.mark.parametrize("raw,want", [
    (0.4, 0.4), (1, 1.0), (None, None), ("0.4", None), (True, None), (0, None), (1.5, None), (-0.2, None)])
def test_tap_vis_accepts_only_a_real_fraction(raw, want):
    assert bs._tap_vis({"t": "m", "a": "up", "vis": raw}) == want
