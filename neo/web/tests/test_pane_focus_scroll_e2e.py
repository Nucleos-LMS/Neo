"""Tap a text box in the phone pane: the field ends up ABOVE the keyboard.

Tapping a text box in the remote page must scroll that page so the field sits
above the on-screen keyboard.

This runs the whole chain, nothing stubbed between the two ends:

  * the REAL SPA (src/__preview__/shell.tsx ?dock&pane=..., built by vite from
    THIS tree) in an iPhone 14 profile, with the keyboard simulated the way
    iOS reports it (the visual viewport shrinks, the layout viewport does not)
    once the pane's typing input takes focus;
  * the REAL browser-session server (``_run_session``) driving a real
    server-side Chromium on a local page whose text box sits near the bottom;
  * the pane's WebSocket is the only fake: a pipe that carries each message
    between the two, verbatim.

The page reports its focused field's rect; the test maps it into the phone's
frame and asserts the WHOLE field is inside the part of the frame the person
can actually see (above the keyboard, inside the pane's frame box).
"""
from __future__ import annotations

import asyncio
import http.server
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

pw_async = pytest.importorskip("playwright.async_api")

from neo.web.routes import browser_session as bs  # noqa: E402

from ._preview_warm import warm  # noqa: E402
from neo.web.tests.chromium_wait import READY_WAIT_S

REPO = Path(__file__).resolve().parents[3]
WEB = REPO / "web"
KB = 336  # iPhone keyboard + the form accessory bar, in CSS px
KB_RISE_MS = 300  # iOS animates the keyboard in after the focus
REQ = "owner@example.com"
TASK = 4316
SHOT = os.environ.get("NEO_PANE_FOCUS_SHOT", "")

# A sign-in-shaped page: a header, some copy, and the text box at 80% of the
# viewport, i.e. exactly where an iPhone keyboard covers the streamed frame.
# Plenty of content below it, so plain scrolling can lift it.
PAGE = ("""<html><head><title>Sign in</title><style>
body{margin:0;font:22px sans-serif}
header{background:#0aa;height:180px}
#code{position:absolute;left:40px;top:80vh;width:500px;height:56px;font-size:28px;border:3px solid #333}
#tail{position:absolute;top:100vh;height:150vh;width:10px}
</style></head><body><header></header><h2>Verify it's you</h2>
<p>Enter the code we sent.</p><input id="code" name="code"><div id="tail"></div>
<script>
let last = '';
setInterval(() => {
  const el = document.getElementById('code');
  const r = el.getBoundingClientRect();
  const s = JSON.stringify({top: r.top, bottom: r.bottom, ih: innerHeight,
                            focused: document.activeElement === el});
  if (s !== last) { last = s; fetch('/rect?j=' + encodeURIComponent(s)).catch(() => {}); }
}, 80);
</script></body></html>""").encode()


def _node_modules() -> Path | None:
    own = WEB / "node_modules"
    if (own / ".bin" / "vite").exists():
        return own
    try:
        common = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=REPO,
                                capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:  # noqa: BLE001
        return None
    main = (REPO / common).resolve().parent / "web" / "node_modules" if common else None
    if main and (main / ".bin" / "vite").exists():
        if not own.exists() and not own.is_symlink():
            own.symlink_to(main)
        return own
    return None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def spa():
    if not _node_modules() or not shutil.which("node"):
        pytest.skip("web/node_modules (vite) or node is missing")
    port = _free_port()
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "NEO_TURN_TOKEN")}
    proc = subprocess.Popen(
        [str(WEB / "node_modules" / ".bin" / "vite"), "--config", "vite.preview.config.ts",
         "--port", str(port), "--strictPort", "--host", "127.0.0.1"],
        cwd=WEB, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(120):
            try:
                urllib.request.urlopen(base + "/preview-shell.html", timeout=2)
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.5)
        else:
            pytest.fail("vite preview server never came up")
        warm(base + "/preview-shell.html?dock")
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.fixture
def site():
    rects: list[dict] = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path.startswith("/rect"):
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                try:
                    rects.append(json.loads(q["j"][0]))
                except Exception:  # noqa: BLE001
                    pass
                self.send_response(204)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(PAGE)

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", rects
    srv.shutdown()


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(bs, "_host_is_internal", lambda h: False)
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setattr(bs, "_PROBE_INTERVAL_S", 30)
    bs._PANE_DRIVERS.clear()
    bs._PARKED.clear()
    bs._LIVE_PANES.clear()


# The pane's socket, both ends in the phone page: the SPA's WebSocket for
# /ws/browser-session/ is replaced by a pipe to the Python side (__paneUp),
# and the server's messages come back through __paneSay. The keyboard rises
# (visual viewport shrinks by KB) a moment after the typing input takes
# focus, the way iOS does it, and drops when it blurs.
_INIT = """
([kb, riseMs]) => {
  window.__kbUp = false
  const vv = window.visualViewport
  const hd = Object.getOwnPropertyDescriptor(VisualViewport.prototype, 'height')
  Object.defineProperty(vv, 'height', { get: () => hd.get.call(vv) - (window.__kbUp ? kb : 0) })
  const isKb = el => !!(el && el.hasAttribute && el.hasAttribute('data-pane-kb'))
  document.addEventListener('focusin', e => {
    if (!isKb(e.target) || window.__kbUp) return
    setTimeout(() => {
      if (!isKb(document.activeElement)) return
      window.__kbUp = true
      vv.dispatchEvent(new Event('resize'))
    }, riseMs)
  })
  document.addEventListener('focusout', e => {
    if (!isKb(e.target)) return
    setTimeout(() => {
      if (isKb(document.activeElement)) return
      window.__kbUp = false
      vv.dispatchEvent(new Event('resize'))
    }, 50)
  })
  const Real = window.WebSocket
  class PipeWS extends EventTarget {
    static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3
    constructor(u) {
      super()
      this.url = String(u)
      this.readyState = 0
      this.onopen = this.onmessage = this.onclose = this.onerror = null
      if (!this.url.includes('/ws/browser-session/')) return new Real(u)
      window.__paneSay = m => this.onmessage && this.onmessage({ data: m })
      setTimeout(() => {
        this.readyState = 1
        this.onopen && this.onopen({})
        window.__paneUp('{"t":"__open"}')
      }, 20)
    }
    send(s) { window.__paneUp(String(s)) }
    close() { this.readyState = 3 }
  }
  window.WebSocket = PipeWS
}
"""


class _Pipe:
    """The server's side of the pane socket: ``_run_session`` reads and writes
    it as a WebSocket; every message crosses into the phone page verbatim."""

    def __init__(self, drop_reveal=False):
        # drop_reveal: the phone's late {"t":"reveal"} never reaches the
        # server, as on the iPhone, where the client-side gate
        # (keyboard measured AND the pane's input still focused) did not fire.
        self.drop_reveal = drop_reveal
        self.dropped = []
        self.q: asyncio.Queue = asyncio.Queue()
        self.page = None
        self.sent: list[dict] = []
        self.up: list[dict] = []
        self.ready = asyncio.Event()
        self.frames = 0
        self.opened = asyncio.Event()

    async def send_text(self, text):
        m = json.loads(text)
        if m.get("t") == "frame":
            self.frames += 1
        else:
            self.sent.append(m)
        if m.get("t") == "ready":
            self.ready.set()
        # Hold the server's messages until the phone's socket exists (the
        # server says "ready" and sends its first frame as soon as it starts).
        await self.opened.wait()
        if self.page is not None:
            try:
                await self.page.evaluate("s => window.__paneSay && window.__paneSay(s)", text)
            except Exception:  # noqa: BLE001 — page closing
                pass

    async def receive_text(self):
        item = await self.q.get()
        if item is None:
            from fastapi import WebSocketDisconnect
            raise WebSocketDisconnect(code=1001)
        return item

    async def close(self):
        self.q.put_nowait(None)

    def from_phone(self, s):
        try:
            m = json.loads(s)
        except Exception:  # noqa: BLE001
            return
        if m.get("t") == "__open":
            self.opened.set()
            return
        if m.get("t") != "ping":
            self.up.append(m)
        if self.drop_reveal and m.get("t") == "reveal":
            self.dropped.append(m)
            return
        self.q.put_nowait(s)


def _visible_box_js():
    # What of the streamed frame the person can see: the img's rect clipped by
    # the frame's scroll box and by the top of the keyboard.
    return """() => {
      const img = document.querySelector("img[alt^='Live browser showing']")
      const wrap = document.querySelector('[data-testid="pane-frame"]')
      const r = img.getBoundingClientRect()
      const w = wrap ? wrap.getBoundingClientRect() : r
      const vv = window.visualViewport
      return {
        imgTop: r.top, imgH: r.height,
        top: Math.max(r.top, w.top, vv.offsetTop),
        bottom: Math.min(r.bottom, w.bottom, vv.offsetTop + vv.height),
      }
    }"""


async def _scenario(spa_base, site_url, rects, shot="", drop_reveal=False):
    pipe = _Pipe(drop_reveal)
    async with pw_async.async_playwright() as p:
        device = dict(p.devices["iPhone 14"])
        device.pop("default_browser_type", None)
        try:
            browser = await p.webkit.launch()
        except Exception:  # noqa: BLE001 — host lacks WebKit's system libs
            browser = await p.chromium.launch()
        ctx = await browser.new_context(**device)
        page = await ctx.new_page()
        await page.expose_function("__paneUp", pipe.from_phone)
        await page.add_init_script(script=f"({_INIT})({json.dumps([KB, KB_RISE_MS])})")
        pipe.page = page

        sess = asyncio.create_task(bs._run_session(
            pipe, bs.WEB_PLATFORM, None, TASK, requester=REQ, start_url=site_url + "/signin"))
        try:
            await page.goto(f"{spa_base}/preview-shell.html?dock&pane={site_url}/signin")
            try:
                await asyncio.wait_for(pipe.ready.wait(), READY_WAIT_S)
            except asyncio.TimeoutError:
                pytest.skip("chromium unavailable for the server session")
            await page.wait_for_selector("img[alt^='Live browser showing']", timeout=30_000)
            await page.wait_for_function("() => { const i = document.querySelector(\"img[alt^='Live browser showing']\"); return i && i.naturalWidth > 0 }")
            await asyncio.sleep(0.8)
            # Hand the wheel to the person, the way "Take over" does.
            if any(m.get("control") == "neo" for m in pipe.sent if m.get("t") in ("ready", "control")):
                pipe.from_phone(json.dumps({"t": "control", "who": "you"}))
                await asyncio.sleep(0.3)
            before = [r for r in rects if not r.get("focused")]
            assert before, "the page never reported its field"
            field = before[-1]
            box = await page.evaluate(_visible_box_js())
            # Tap the middle of the field, where it is drawn in the frame now.
            y = box["imgTop"] + (field["top"] + field["bottom"]) / 2 / field["ih"] * box["imgH"]
            img = page.locator("img[alt^='Live browser showing']")
            ib = await img.bounding_box()
            x = ib["x"] + ib["width"] * (40 + 250) / bs.VIEWPORT_W
            assert y < 844, f"the field is drawn off the phone screen before the tap (y={y:.0f})"
            await page.touchscreen.tap(x, y)
            # The keyboard rises, the pane settles, the page scrolls.
            deadline = time.monotonic() + 6
            ok = None
            while time.monotonic() < deadline:
                await asyncio.sleep(0.25)
                foc = [r for r in rects if r.get("focused")]
                if not foc:
                    continue
                f = foc[-1]
                box = await page.evaluate(_visible_box_js())
                kb_up = await page.evaluate("() => window.__kbUp")
                if not kb_up:
                    continue
                top = box["imgTop"] + f["top"] / f["ih"] * box["imgH"]
                bot = box["imgTop"] + f["bottom"] / f["ih"] * box["imgH"]
                ok = (top >= box["top"] - 1 and bot <= box["bottom"] + 1,
                      {"field_css": [round(top), round(bot)],
                       "visible_css": [round(box["top"]), round(box["bottom"])],
                       "field_remote": [round(f["top"]), round(f["bottom"])], "ih": f["ih"]})
                if ok[0]:
                    await asyncio.sleep(1.2)  # a frame of the scrolled page
                    break
            if shot:
                await page.evaluate("""(kb) => {
                  if (!window.__kbUp || document.getElementById('__fakekb')) return
                  const d = document.createElement('div'); d.id = '__fakekb'
                  d.style.cssText = `position:fixed;left:0;right:0;bottom:0;height:${kb}px;` +
                    'background:#2b2b2e;color:#aaa;font:14px sans-serif;display:flex;' +
                    'align-items:center;justify-content:center;z-index:2147483647;pointer-events:none'
                  d.textContent = 'simulated iOS keyboard'
                  document.body.appendChild(d)
                }""", KB)
                Path(shot).parent.mkdir(parents=True, exist_ok=True)
                await page.screenshot(path=shot)
            return ok, pipe
        finally:
            pipe.page = None
            pipe.opened.set()
            pipe.q.put_nowait(json.dumps({"t": "close"}))
            done, _ = await asyncio.wait({sess}, timeout=3)
            if not done:
                await bs.close_pane(TASK, REQ)
            try:
                await asyncio.wait_for(sess, 30)
            except Exception:  # noqa: BLE001
                sess.cancel()
            await browser.close()


def test_tapping_a_low_text_box_lifts_it_above_the_keyboard(spa, site, quiet):
    site_url, rects = site
    ok, pipe = asyncio.run(_scenario(spa, site_url, rects, SHOT))
    assert ok is not None, ("the field never took focus with the keyboard up; from the phone: "
                            f"{[m.get('t') for m in pipe.up]}")
    assert ok[0], ("the tapped text box is not inside the visible part of the frame "
                   f"(keyboard up): {ok[1]}; from the phone: "
                   f"{[m for m in pipe.up if m.get('t') not in ('m',)]}")


def test_the_server_lifts_the_field_on_focus_without_the_phones_reveal(spa, site, quiet):
    """The regression itself: on the iPhone the client's late "reveal" never
    arrived, so the field stayed under the keyboard. The tap alone (its "up"
    carries the visible share) must get the field into view: the server
    scrolls it as soon as the focus lands."""
    site_url, rects = site
    ok, pipe = asyncio.run(_scenario(spa, site_url, rects, drop_reveal=True))
    ups = [m for m in pipe.up if m.get("t") == "m" and m.get("a") == "up"]
    assert ok is not None, ("the field never took focus with the keyboard up; from the phone: "
                            f"{[m.get('t') for m in pipe.up]}")
    assert ok[0], ("with no client reveal, the tapped text box stayed outside the visible "
                   f"part of the frame: {ok[1]}; tap up={ups}")
