"""The right-pane browser on an iPhone, driven as a user.

Regression: on iPhone Safari the pane was
unusable once the keyboard opened. The streamed page shrank to a ~70px strip
under the pane's own chrome; the thread behind the pane (a Connect card, its
"Reply" box) showed through and took the iOS keyboard's focus; the
keyboard flickered; and a swipe never scrolled the remote page while Neo held
the wheel.

These tests drive the REAL thread page and dock (src/__preview__/shell.tsx
?dock&pane=..., built by vite from THIS tree) at iPhone 14 size. A fake
WebSocket plays the browser-session server and streams a real JPEG frame; the
keyboard is simulated the way iOS reports it: the visual viewport shrinks by
the keyboard's height while the layout viewport does not.

The engine is WebKit when this host can launch it, else Chromium with the
iPhone 14 profile (touch, DPR 3, mobile UA); the box that ships Neo lacks
WebKit's system libraries.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest

playwright_sync = pytest.importorskip("playwright.sync_api")

from ._preview_warm import warm  # noqa: E402

REPO = Path(__file__).resolve().parents[3]
WEB = REPO / "web"
KB = 336  # iPhone keyboard + the form accessory bar, in CSS px
SHOT_DIR = os.environ.get("NEO_MOBILE_PANE_SHOTS", "")
PAGE_URL = "https://portal.vendor.example/account/login"


def _node_modules() -> Path | None:
    """This tree's web/node_modules; a fresh worktree borrows the main
    checkout's (the dependency set, not code, so it does not decide what is
    being tested)."""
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
def server():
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


@pytest.fixture(scope="module")
def engine():
    with playwright_sync.sync_playwright() as p:
        device = dict(p.devices["iPhone 14"])
        device.pop("default_browser_type", None)
        try:
            browser, name = p.webkit.launch(), "webkit"
        except Exception:  # noqa: BLE001 — host lacks WebKit's system libs
            browser, name = p.chromium.launch(), "chromium"
        yield browser, device, name
        browser.close()


_FAKE_PAGE = """<html><body style="margin:0;font-family:sans-serif;background:#fff">
<div style="background:#0aa;height:160px;display:flex;align-items:center;justify-content:center">
<div style="background:#123;color:#fff;padding:24px 40px;font-size:28px">Acme Portal</div></div>
<div style="padding:24px;font-size:22px"><h2>My Account</h2><p>Username</p>
<div style="border:2px solid #333;height:44px"></div><p>Password</p>
<div style="border:2px solid #333;height:44px"></div>
<div style="margin-top:24px;background:#2cc;height:48px"></div>""" + "".join(
    f"<p>Line {i}: manage orders, invoices, messages.</p>" for i in range(30)) + "</div></body></html>"


@pytest.fixture(scope="module")
def jpeg(engine) -> str:
    browser, _, _ = engine
    page = browser.new_page(viewport={"width": 412, "height": 915})
    page.set_content(_FAKE_PAGE)
    data = page.screenshot(type="jpeg", quality=70)
    page.close()
    return base64.b64encode(data).decode()


_INIT = """
([kb, frame, url]) => {
  window.__kbUp = false
  window.__paneSent = []
  const vv = window.visualViewport
  const hd = Object.getOwnPropertyDescriptor(VisualViewport.prototype, 'height')
  Object.defineProperty(vv, 'height', { get: () => hd.get.call(vv) - (window.__kbUp ? kb : 0) })
  const Real = window.WebSocket
  class FakeWS extends EventTarget {
    static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3
    constructor(u) {
      super()
      this.url = String(u)
      this.readyState = 0
      this.onopen = this.onmessage = this.onclose = this.onerror = null
      if (!this.url.includes('/ws/browser-session/')) return
      setTimeout(() => {
        this.readyState = 1
        this.onopen && this.onopen({})
        const say = m => this.onmessage && this.onmessage({ data: JSON.stringify(m) })
        say({ t: 'ready', where: 'server', device: '', url, control: 'neo' })
        say({ t: 'frame', data: frame })
        window.__paneSay = say
      }, 50)
    }
    send(s) { try { window.__paneSent.push(JSON.parse(s)) } catch (e) {} }
    close() { this.readyState = 3 }
  }
  window.WebSocket = FakeWS
  window.__RealWebSocket = Real
}
"""


def _open(server, engine, jpeg):
    browser, device, _ = engine
    ctx = browser.new_context(**device)
    page = ctx.new_page()
    page.add_init_script(script=f"({_INIT})({json.dumps([KB, jpeg, PAGE_URL])})")
    page.goto(f"{server}/preview-shell.html?dock&pane={PAGE_URL}")
    page.wait_for_selector("img[alt^='Live browser showing']", timeout=30_000)
    page.wait_for_timeout(400)
    return ctx, page


def _keyboard_up(page):
    page.evaluate("""() => {
      const i = document.querySelector('[aria-label="Type into the page"]')
      i.focus({ preventScroll: true })
      window.__kbUp = true
      window.visualViewport.dispatchEvent(new Event('resize'))
    }""")
    page.wait_for_timeout(900)


def _shot(page, name):
    if not SHOT_DIR:
        return
    # Paint the simulated keyboard so the picture reads like the phone. It
    # never takes a hit test (pointer-events:none), so it is added last.
    page.evaluate("""(kb) => {
      if (!window.__kbUp || document.getElementById('__fakekb')) return
      const d = document.createElement('div'); d.id = '__fakekb'
      d.style.cssText = `position:fixed;left:0;right:0;bottom:0;height:${kb}px;background:#2b2b2e;` +
        'color:#aaa;font:14px sans-serif;display:flex;align-items:center;justify-content:center;' +
        'z-index:2147483647;pointer-events:none'
      d.textContent = 'simulated iOS keyboard'
      document.body.appendChild(d)
    }""", KB)
    Path(SHOT_DIR).mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(Path(SHOT_DIR) / name))


def _touch(page, kind_points):
    """Dispatch a touch sequence on the frame: [(type, x, y), ...]."""
    page.evaluate("""(seq) => {
      const img = document.querySelector("img[alt^='Live browser showing']")
      let id = 1
      for (const [type, x, y] of seq) {
        const t = new Touch({ identifier: id, target: img, clientX: x, clientY: y })
        const live = type === 'touchend' ? [] : [t]
        img.dispatchEvent(new TouchEvent(type, { bubbles: true, cancelable: true,
          touches: live, targetTouches: live, changedTouches: [t] }))
      }
    }""", kind_points)


def _frame_center(page):
    return page.evaluate("""() => {
      const r = document.querySelector("img[alt^='Live browser showing']").getBoundingClientRect()
      const vv = window.visualViewport
      const top = Math.max(r.top, vv.offsetTop), bottom = Math.min(r.bottom, vv.offsetTop + vv.height)
      return [r.left + r.width / 2, (top + bottom) / 2]
    }""")


def test_keyboard_up_the_frame_gets_at_least_half_the_visible_height(server, engine, jpeg):
    ctx, page = _open(server, engine, jpeg)
    try:
        _keyboard_up(page)
        m = page.evaluate("""() => {
          const r = document.querySelector("img[alt^='Live browser showing']").getBoundingClientRect()
          const wrap = document.querySelector('[data-testid="pane-frame"]').getBoundingClientRect()
          const vv = window.visualViewport
          const top = Math.max(r.top, wrap.top, vv.offsetTop)
          const bottom = Math.min(r.bottom, wrap.bottom, vv.offsetTop + vv.height)
          return { shown: Math.max(0, bottom - top), visible: vv.height,
                   typing: !!document.querySelector('[data-pane-typing="1"]') }
        }""")
        _shot(page, f"mobile-pane-keyboard-{engine[2]}.png")
        assert m["typing"], "the keyboard simulation did not put the pane in typing mode"
        assert m["shown"] >= 0.5 * m["visible"], (
            f"keyboard up: the streamed page shows {m['shown']:.0f}px of {m['visible']:.0f}px visible")
    finally:
        ctx.close()


_THREAD_HITS = """() => {
  const dock = document.querySelector('[data-pane-dock]')
  const backdrop = document.querySelector('[data-pane-backdrop]')
  const bad = []
  for (let y = 2; y < window.innerHeight; y += 16) {
    for (let x = 4; x < window.innerWidth; x += 24) {
      const el = document.elementFromPoint(x, y)
      if (!el) continue
      if (dock && dock.contains(el)) continue
      if (backdrop && backdrop.contains(el)) continue
      bad.push(`${x},${y}:${el.tagName.toLowerCase()}.${String(el.className).slice(0, 40)}`)
    }
  }
  return bad
}"""

_DOCK_ALPHA = """() => {
  const bg = getComputedStyle(document.querySelector('[data-pane-dock]')).backgroundColor
  const m = bg.match(/rgba?\\(([^)]+)\\)/)
  const parts = m ? m[1].split(/[ ,/]+/).filter(Boolean) : []
  return parts.length === 4 ? Number(parts[3]) : (bg === 'transparent' ? 0 : 1)
}"""

_STEAL_FOCUS = """() => {
  const dock = document.querySelector('[data-pane-dock]')
  const fields = [...document.querySelectorAll('input, textarea, [contenteditable="true"]')]
    .filter(f => !dock.contains(f))
  const took = []
  for (const f of fields) {
    f.focus()
    if (document.activeElement === f) took.push(f.getAttribute('aria-label') || f.tagName)
  }
  return { fields: fields.length, took }
}"""


def test_the_pane_is_an_opaque_top_layer_over_the_thread(server, engine, jpeg):
    ctx, page = _open(server, engine, jpeg)
    try:
        assert page.evaluate(_DOCK_ALPHA) == 1, "the pane lets the thread show through"
        assert page.evaluate(_THREAD_HITS) == []
        _keyboard_up(page)
        _shot(page, f"mobile-pane-layers-{engine[2]}.png")
        hits = page.evaluate(_THREAD_HITS)
        assert hits == [], f"thread elements hit-testable with the keyboard up: {hits[:6]}"
        steal = page.evaluate(_STEAL_FOCUS)
        assert steal["fields"] > 0, "the thread rendered no inputs; the check proves nothing"
        assert steal["took"] == [], f"thread inputs can take focus under the pane: {steal['took']}"
    finally:
        ctx.close()


def test_one_stable_hidden_input_keeps_focus_through_taps(server, engine, jpeg):
    ctx, page = _open(server, engine, jpeg)
    try:
        _keyboard_up(page)
        info = page.evaluate("""() => {
          const i = document.querySelector('[aria-label="Type into the page"]')
          const r = i.getBoundingClientRect()
          return { font: parseFloat(getComputedStyle(i).fontSize), left: r.left, top: r.top,
                   w: window.innerWidth, h: window.innerHeight,
                   count: document.querySelectorAll('[data-pane-kb]').length }
        }""")
        # < 16px makes iOS zoom the whole page on focus; off-screen makes it
        # scroll to reveal the caret. Either one moves the layout under you.
        assert info["font"] >= 16, f"hidden input font {info['font']}px: iOS zooms on focus"
        assert 0 <= info["left"] < info["w"] and 0 <= info["top"] < info["h"], info
        assert info["count"] == 1, "more than one typing input in the pane"
        x, y = _frame_center(page)
        _touch(page, [("touchstart", x, y), ("touchend", x, y)])
        page.wait_for_timeout(300)
        still = page.evaluate("document.activeElement?.getAttribute('aria-label')")
        assert still == "Type into the page"
    finally:
        ctx.close()


def test_a_swipe_scrolls_the_remote_page_even_while_neo_drives(server, engine, jpeg):
    ctx, page = _open(server, engine, jpeg)
    try:
        x, y = _frame_center(page)
        page.evaluate("window.__paneSent.length = 0")
        _touch(page, [("touchstart", x, y + 60), ("touchmove", x, y + 30),
                      ("touchmove", x, y - 10), ("touchend", x, y - 10)])
        page.wait_for_timeout(200)
        sent = page.evaluate("window.__paneSent")
        wheels = [m for m in sent if m.get("t") == "wheel"]
        assert wheels, f"a swipe sent no scroll to the page (sent: {[m.get('t') for m in sent]})"
        assert sum(m["dy"] for m in wheels) > 0, "a swipe up must scroll the page down"
        assert not [m for m in sent if m.get("t") == "m"], "a swipe must not click"
    finally:
        ctx.close()
