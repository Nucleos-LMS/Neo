"""Long-press on thread links, before and after the browser pane (
Avery on his iPhone).

Two asks:
  1. The long-press link menu is ADDED to, never replaced: every item it
     had stays, and a thread link (an outside site, which a TAP now opens in
     the pane) offers "Open in browser" -- the device's own browser.
  2. "After I used the browser pane, long press on links stops working."

The pane keeps its hidden typing field focused on purpose (each pane control
preventDefaults pointerdown so the keyboard stays up), so closing the dock
REMOVED a still-focused field. Removal fires no blur; iOS keeps the editing
session it opened for that field, and its text loupe then claims every later
long-press with a touchcancel -- which LinkLongPress treated as a lift. Fix:
the pane and the dock blur what has focus inside them before they unmount
(lib/releaseFocus.ts), and a touchcancel no longer ends a press (only a lift,
a moved finger, a scroll after the cancel, or a new press do).

Drives the REAL thread page + dock (src/__preview__/shell.tsx ?dock&links,
built by vite from THIS tree) in Chromium with the iPhone 14 profile and REAL
touch input (CDP Input.dispatchTouchEvent, so the pointer and touch events
are the browser's own). The fake pane socket is test_mobile_pane_e2e's.
WebKit itself cannot launch on the box that ships Neo (missing system libs),
so iOS's loupe is played by the touchcancel it sends.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path

import pytest

playwright_sync = pytest.importorskip("playwright.sync_api")

from .test_mobile_pane_e2e import _INIT, server  # noqa: E402,F401  (fixture)

SHOT_DIR = os.environ.get("NEO_PANE_LONGPRESS_SHOTS", "")
EXT = "a[href='https://example.com/renewal']"
APP = "a[href='/app/tasks/12']"
FRAME = "img[alt^='Live browser showing']"

# What the menu offers, per link kind. Nothing is ever removed or renamed;
# an outside link pressed in a thread also offers "Open in new Neo tab" FIRST
# (a new right-pane tab). This option must not disappear.
EXT_ITEMS = ["Open in new Neo tab", "Open in browser", "Copy link"]
APP_ITEMS = ["Open in new Neo tab", "Open in browser tab", "Copy link"]

# Every blur of the pane's typing field, and whether the field was still in
# the page when it happened (a blur on a removed node ends nothing on iOS).
_BLUR_PROBE = """
window.__kbBlurs = []
document.addEventListener('blur', e => {
  const t = e.target
  if (t && t.hasAttribute && t.hasAttribute('data-pane-kb')) window.__kbBlurs.push(t.isConnected)
}, true)
"""


@pytest.fixture(scope="module")
def chromium():
    with playwright_sync.sync_playwright() as p:
        device = dict(p.devices["iPhone 14"])
        device.pop("default_browser_type", None)
        try:
            browser = p.chromium.launch()
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"chromium cannot launch here: {exc}")
        yield browser, device
        browser.close()


@pytest.fixture(scope="module")
def jpeg(chromium) -> str:
    browser, _ = chromium
    page = browser.new_page(viewport={"width": 412, "height": 915})
    page.set_content("<body style='margin:0;background:#0aa;font:40px sans-serif'>Renewal page</body>")
    data = page.screenshot(type="jpeg", quality=70)
    page.close()
    return base64.b64encode(data).decode()


class Phone:
    def __init__(self, server, chromium, jpeg):
        browser, device = chromium
        self.ctx = browser.new_context(**device)
        self.page = self.ctx.new_page()
        self.page.add_init_script(script=f"({_INIT})({json.dumps([336, jpeg, 'https://example.com/renewal'])})")
        self.page.add_init_script(script=_BLUR_PROBE)
        self.page.goto(f"{server}/preview-shell.html?dock&links")
        self.page.wait_for_selector(EXT, timeout=30_000)
        # Thread links open the pane only on a /tasks/N page (currentThreadNumber).
        self.page.evaluate("history.replaceState(history.state, '', '/tasks/4201')")
        self.page.wait_for_timeout(500)
        self.cdp = self.ctx.new_cdp_session(self.page)

    def touch(self, kind, x=0.0, y=0.0):
        pts = [] if kind in ("touchEnd", "touchCancel") else [{"x": x, "y": y, "id": 1}]
        self.cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": pts})

    def tap(self, x, y):
        self.touch("touchStart", x, y)
        self.page.wait_for_timeout(60)
        self.touch("touchEnd")

    def tap_until_click(self, sel, tries=3):
        """Tap `sel` until the browser delivers a CLICK to it, then return.

        The swipe above is three CDP touch events back to back: an infinite-
        velocity flick. Chromium swallows a tap that lands within ~0.5 s of
        such a gesture's tail (the pointer and touch events arrive, no click
        follows, nothing in the page changes; ~1 run in 8 under load, 0 of 60
        with a 0.9 s pause or a human-speed swipe). A
        tap the browser never turned into a click says nothing about the dock,
        so it is repeated, as a person would. A click that WAS delivered and
        left the dock open is not retried: the caller's assert fails on it.
        """
        for _ in range(tries):
            self.page.evaluate("""(s) => {
              window.__chevClicks = 0
              document.addEventListener('click', e => {
                if (e.target.closest && e.target.closest(s)) window.__chevClicks++
              }, { capture: true, once: true })
            }""", sel)
            self.tap(*self.point(sel))
            self.page.wait_for_timeout(250)
            if self.page.evaluate("window.__chevClicks"):
                return
        raise AssertionError(f"{sel}: {tries} taps and the browser delivered no click")

    def point(self, sel):
        self.page.locator(sel).first.scroll_into_view_if_needed()
        self.page.wait_for_timeout(150)
        x, y, hit = self.page.evaluate("""(s) => {
          const e = document.querySelector(s); const r = e.getClientRects()[0]
          const x = r.x + Math.min(20, r.width / 2), y = r.y + r.height / 2
          const h = document.elementFromPoint(x, y)
          return [x, y, !!h && e.contains(h)]
        }""", sel)
        assert hit, f"{sel} is not the element under its own centre"
        return x, y

    def menu(self):
        return self.page.evaluate(
            "() => [...document.querySelectorAll('[data-testid=link-menu] [role=menuitem]')]"
            ".map(e => e.textContent.trim())")

    def long_press(self, sel, shot=None, ios_cancel=False):
        x, y = self.point(sel)
        self.touch("touchStart", x, y)
        if ios_cancel:
            # What iOS does when its own gesture (the text loupe of an editing
            # session left open) claims the touch: touchcancel, finger still down.
            self.page.wait_for_timeout(120)
            self.page.evaluate("""() => window.dispatchEvent(new TouchEvent('touchcancel',
              { bubbles: true, cancelable: false, touches: [], changedTouches: [] }))""")
        self.page.wait_for_timeout(650)
        items = self.menu()
        if shot:
            _shot(self.page, shot)
        self.touch("touchEnd")
        self.page.wait_for_timeout(150)
        self.tap(6, 420)  # dismiss (the menu's backdrop)
        self.page.wait_for_timeout(250)
        assert self.menu() == [], "the link menu did not close"
        return items

    def use_pane_and_close(self, shot=None):
        self.tap(*self.point(EXT))  # a thread link TAP opens the pane
        self.page.wait_for_selector(FRAME, timeout=15_000)
        self.page.wait_for_timeout(400)
        r = self.page.locator(FRAME).bounding_box()
        cx, cy = r["x"] + r["width"] / 2, r["y"] + r["height"] / 2
        self.tap(cx, cy)  # click the page: focuses the typing field
        self.page.wait_for_timeout(300)
        assert self.page.evaluate("document.activeElement?.hasAttribute('data-pane-kb')"), \
            "tapping the frame did not focus the pane's typing field"
        self.page.keyboard.type("abc")
        self.touch("touchStart", cx, cy + 40)
        self.touch("touchMove", cx, cy)
        self.touch("touchMove", cx, cy - 40)
        self.touch("touchEnd")
        self.page.wait_for_timeout(300)
        if shot:
            _shot(self.page, shot)
        # Close the dock with its own chevron, as on the phone. Its pointerdown
        # keeps the typing field focused right up to the unmount.
        self.tap_until_click("[aria-label='Collapse the pin dock']")
        self.page.wait_for_timeout(600)
        assert self.page.evaluate("!document.querySelector('[data-pane-dock]')"), "the dock did not close"
        assert self.page.evaluate("document.querySelectorAll('[inert]').length") == 0

    def close(self):
        self.ctx.close()


def _shot(page, name):
    if SHOT_DIR:
        Path(SHOT_DIR).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(SHOT_DIR) / name))


@pytest.fixture
def phone(server, chromium, jpeg):  # noqa: F811
    p = Phone(server, chromium, jpeg)
    yield p
    p.close()


def test_menu_items_are_kept_and_long_press_survives_the_pane(phone):
    before_ext = phone.long_press(EXT, "plink2-before-thread-link.png")
    before_app = phone.long_press(APP, "plink2-before-neo-link.png")
    assert before_ext == EXT_ITEMS, before_ext
    assert before_app == APP_ITEMS, before_app
    assert "Open in browser" in before_ext

    for rnd in range(2):  # used, closed, used again, closed again
        phone.use_pane_and_close("plink2-pane-in-use.png" if rnd == 0 else None)
        after_ext = phone.long_press(EXT, f"plink2-after-pane-{rnd + 1}-thread-link.png")
        after_app = phone.long_press(APP)
        assert after_ext == before_ext, f"round {rnd + 1}: {after_ext} != {before_ext}"
        assert after_app == before_app, f"round {rnd + 1}: {after_app} != {before_app}"


def test_closing_the_dock_blurs_the_pane_typing_field_while_still_in_the_page(phone):
    phone.use_pane_and_close()
    blurs = phone.page.evaluate("window.__kbBlurs")
    assert blurs and blurs[-1] is True, (
        f"the pane's typing field was removed while focused (blurs seen: {blurs}); "
        "iOS keeps that editing session and its loupe eats later long-presses")


def test_long_press_after_the_pane_survives_ios_touchcancel(phone):
    phone.use_pane_and_close()
    items = phone.long_press(EXT, "plink2-after-pane-ios-touchcancel.png", ios_cancel=True)
    assert items == EXT_ITEMS, f"a touchcancel mid-hold lost the menu: {items}"


DRIVE = "https://drive.google.com/file/d/1AbCdEf/view"


def test_outside_link_open_in_new_neo_tab_opens_a_new_pane_tab(phone):
    """Long-press a Drive link in the thread: the menu leads with "Open in new
    Neo tab", and tapping it opens the link in a NEW tab of the right-pane
    browser (the path a plain tap takes) -- not window.open, not the tab the
    pane is already on."""
    page = phone.page
    page.evaluate("""(u) => { const a = document.querySelector("a[href='https://example.com/renewal']");
      a.setAttribute('href', u); a.textContent = 'Q4 plan (Drive)' }""", DRIVE)
    page.evaluate("""() => { window.__opened = []; window.open = (...a) => { window.__opened.push(a); return null }
      window.__wsUrls = []; const W = window.WebSocket
      window.WebSocket = class extends W { constructor(u) { super(u); window.__wsUrls.push(String(u)) } } }""")
    sel = f"a[href='{DRIVE}']"
    x, y = phone.point(sel)
    phone.touch("touchStart", x, y)
    page.wait_for_timeout(500)
    # Lift inside the menu's click-swallow window (700ms), as a thumb does.
    phone.touch("touchEnd")
    page.wait_for_timeout(150)
    assert phone.menu() == EXT_ITEMS, phone.menu()
    _shot(page, "pnewtab-menu.png")
    item = page.locator("[data-testid=link-menu] [role=menuitem]", has_text="Open in new Neo tab")
    bx = item.bounding_box()
    phone.tap(bx["x"] + bx["width"] / 2, bx["y"] + bx["height"] / 2)
    page.wait_for_selector(FRAME, timeout=15_000)
    assert phone.menu() == [], "the menu stayed open"
    assert page.evaluate("window.__opened") == [], "it opened a separate browser window"
    urls = [u for u in page.evaluate("window.__wsUrls") if "/ws/browser-session/" in u]
    assert urls, "the pane never connected"
    from urllib.parse import parse_qs, urlparse
    q = parse_qs(urlparse(urls[0]).query)
    assert q.get("url") == [DRIVE], q
    assert q.get("newtab") == ["1"], f"the pane did not ask for a NEW tab: {q}"
    assert "tab" not in q, f"it attached to an existing tab: {q}"
    _shot(page, "pnewtab-pane-opened.png")
