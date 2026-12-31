#!/usr/bin/env python3
"""Desktop-Chrome values for the SERVER-launched browser, and varied-timing
input for the bridge.

WHAT IT DOES. When an app record asks for it, the headless Chromium this
server launches reports the values a desktop Chrome on Linux reports: the user
agent and Client Hints, ``navigator.webdriver``, plugins, languages, graphics
and core count. A site then treats it like a desktop browser and not like a
headless one.

WHY (measured, amazon.com from this box):

    server headless     amazon.com -> HTTP 202, EMPTY body, empty <title>
                        navigator.webdriver = true
                        UA "HeadlessChrome/149", uaData brands ["HeadlessChrome", ...]
                        navigator.plugins = 0, window.chrome absent
                        WebGL renderer "SwiftShader" (software raster)
    desktop bridge      amazon.com -> the signed-in homepage
                        navigator.webdriver = false, Chrome/154 on an M5 Mac,
                        5 plugins, Metal WebGL

The desktop bridge drives the person's own Chrome, whose values are already
those of a desktop browser, so none of the overrides below apply to it. It gets
a separate layer for input timing and automation markers: see "THE BRIDGE PATH"
further down.

It is deliberately NOT a dependency on ``playwright-extra`` /
``puppeteer-extra-plugin-stealth``: those are a Node toolchain (the two
packages have sat unused in package.json), and Neo's browser
work is Python. These are the same overrides, as data this repo owns.

OPT-IN PER RECORD, never global: a record says ``"stealth": true`` and that
app's server-launched context gets the overrides. Applying them everywhere
would also change what our own sites see in a test.

LIMITS: only the values above change. The server's address, the TLS handshake
and a missing login cookie stay as they are, and a site may refuse because of
any of them. For such a site the `device_browser` permission is the answer.
Check a site's terms on automated use before turning this on.
"""
from __future__ import annotations

import re

# Removes the `--enable-automation` blink feature, which is what sets
# navigator.webdriver at the source. Patching the getter in JS leaves the
# native one shadowed; turning the feature off changes it at the source.
LAUNCH_ARGS: tuple[str, ...] = (
    "--disable-blink-features=AutomationControlled",
)

# Chromium's own UA with "Headless" removed and the build pinned to the
# x.0.0.0 form real Chrome has shipped since the UA-reduction rollout. Stays
# on Linux on purpose: claiming macOS from this box would contradict the
# platform, the GPU string and the font list.
UA_TEMPLATE = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36")

# The WebGL names a Linux desktop with an Intel GPU reports, used in place of
# SwiftShader (the software rasterizer headless Chromium reports).
WEBGL_VENDOR = "Google Inc. (Intel)"
WEBGL_RENDERER = ("ANGLE (Intel, Mesa Intel(R) UHD Graphics (CML GT2), "
                  "OpenGL 4.6 (Core Profile) Mesa 23.2.1)")


def major_of(version: str | None) -> str:
    """Major version out of whatever Playwright reports ("149.0.7827.55",
    "HeadlessChrome/149.0.7827.55"). Falls back to a recent major rather than
    raising: a UA that is one release stale is survivable, a crashed run is not.
    """
    m = re.search(r"(\d+)", str(version or ""))
    return m.group(1) if m else "149"


def user_agent(version: str | None = None) -> str:
    return UA_TEMPLATE.format(major=major_of(version))


def ua_metadata(version: str | None = None) -> dict:
    """`userAgentMetadata` for CDP Emulation.setUserAgentOverride — the Client
    Hints half of the UA. Without it `navigator.userAgentData.brands` still
    says "HeadlessChrome" however the UA string reads, and Chrome sends
    Sec-CH-UA headers that contradict it on every request.
    """
    major = major_of(version)
    return {
        "brands": [
            {"brand": "Chromium", "version": major},
            {"brand": "Google Chrome", "version": major},
            {"brand": "Not=A?Brand", "version": "24"},
        ],
        "fullVersion": f"{major}.0.0.0",
        "platform": "Linux",
        "platformVersion": "6.8.0",
        "architecture": "x86",
        "model": "",
        "mobile": False,
    }


def init_script(version: str | None = None) -> str:
    """JS run before any page script, in every frame."""
    return _INIT_JS.replace("__WEBGL_VENDOR__", WEBGL_VENDOR) \
                   .replace("__WEBGL_RENDERER__", WEBGL_RENDERER)


_INIT_JS = r"""
(() => {
  // Each override is installed through this, so Function.prototype.toString on
  // a patched getter reads "function () { [native code] }" like every other
  // builtin.
  const native = new WeakMap();
  const define = (obj, prop, getter) => {
    native.set(getter, true);
    try {
      Object.defineProperty(obj, prop, { get: getter, configurable: true, enumerable: true });
    } catch (e) {}
  };
  const toString = Function.prototype.toString;
  Function.prototype.toString = new Proxy(toString, {
    apply(target, thisArg, args) {
      if (native.has(thisArg)) return 'function () { [native code] }';
      return Reflect.apply(target, thisArg, args);
    },
  });
  native.set(Function.prototype.toString, true);

  // 1. navigator.webdriver. --disable-blink-features=AutomationControlled
  //    already clears this; the delete covers a launch path that
  //    forgets the arg.
  try { delete Object.getPrototypeOf(navigator).webdriver; } catch (e) {}

  // 2. window.chrome. Absent in headless, present in desktop Chrome.
  if (!window.chrome) {
    window.chrome = {
      app: { isInstalled: false, InstallState: { DISABLED: 'disabled', INSTALLED: 'installed', NOT_INSTALLED: 'not_installed' }, RunningState: { CANNOT_RUN: 'cannot_run', READY_TO_RUN: 'ready_to_run', RUNNING: 'running' } },
      csi: function () {},
      loadTimes: function () {},
    };
  }

  // 3. Plugins and mimeTypes. Headless reports zero; desktop Chrome ships the
  //    built-in PDF viewer set.
  const pluginData = [
    { name: 'PDF Viewer', filename: 'internal-pdf-viewer' },
    { name: 'Chrome PDF Viewer', filename: 'internal-pdf-viewer' },
    { name: 'Chromium PDF Viewer', filename: 'internal-pdf-viewer' },
    { name: 'Microsoft Edge PDF Viewer', filename: 'internal-pdf-viewer' },
    { name: 'WebKit built-in PDF', filename: 'internal-pdf-viewer' },
  ];
  if (navigator.plugins.length === 0) {
    const mimes = [
      { type: 'application/pdf', suffixes: 'pdf', description: 'Portable Document Format' },
      { type: 'text/pdf', suffixes: 'pdf', description: 'Portable Document Format' },
    ];
    // Object.assign onto a MimeType/Plugin instance THROWS: those interfaces
    // expose getter-only accessors, so the properties have to be defined, not
    // written (the assign threw and every later override in
    // this script, WebGL included, silently never ran).
    const build = (proto, props) => {
      const obj = Object.create(proto);
      for (const [k, v] of Object.entries(props)) {
        Object.defineProperty(obj, k, { get: () => v, enumerable: true, configurable: true });
      }
      return obj;
    };
    const makeList = (items, proto, key) => {
      const list = Object.create(proto);
      items.forEach((item, i) => {
        Object.defineProperty(list, i, { get: () => item, enumerable: true, configurable: true });
        Object.defineProperty(list, item[key], { get: () => item, configurable: true });
      });
      Object.defineProperty(list, 'length', { value: items.length, configurable: true });
      list.item = (i) => items[i] || null;
      list.namedItem = (n) => items.find((x) => x[key] === n) || null;
      return list;
    };
    const mimeObjs = mimes.map((m) => build(MimeType.prototype, m));
    const pluginObjs = pluginData.map((p) => {
      const plugin = build(Plugin.prototype, { name: p.name, filename: p.filename,
                                               description: 'Portable Document Format',
                                               length: mimeObjs.length });
      mimeObjs.forEach((m, i) => {
        Object.defineProperty(plugin, i, { get: () => m, enumerable: true, configurable: true });
      });
      return plugin;
    });
    mimeObjs.forEach((m) => {
      Object.defineProperty(m, 'enabledPlugin', { get: () => pluginObjs[0], configurable: true });
    });
    const plugins = makeList(pluginObjs, PluginArray.prototype, 'name');
    const mimeTypes = makeList(mimeObjs, MimeTypeArray.prototype, 'type');
    define(Object.getPrototypeOf(navigator), 'plugins', () => plugins);
    define(Object.getPrototypeOf(navigator), 'mimeTypes', () => mimeTypes);
    define(Object.getPrototypeOf(navigator), 'pdfViewerEnabled', () => true);
  }

  // 4. languages. Headless sends a single-entry list; a browser a person uses
  //    has the language and its base.
  // The Client-Hints override feeds acceptLanguage straight into
  // navigator.languages, so without this the list reads ["en-US","en;q=0.9"]
  // — a q-value where a desktop browser has none.
  if (navigator.languages.join() !== 'en-US,en') {
    define(Object.getPrototypeOf(navigator), 'languages', () => Object.freeze(['en-US', 'en']));
  }

  // 5. Notification permission. In headless, Permissions.query says "prompt"
  //    while Notification.permission says "denied". A desktop profile
  //    gives the same answer in both places.
  const query = navigator.permissions && navigator.permissions.query;
  if (query) {
    const patched = function query(parameters) {
      if (parameters && parameters.name === 'notifications') {
        return Promise.resolve({ state: Notification.permission, name: 'notifications', onchange: null });
      }
      return Reflect.apply(query, navigator.permissions, arguments);
    };
    native.set(patched, true);
    navigator.permissions.query = patched;
  }

  // 6. WebGL. Report the desktop GPU names above in place of "SwiftShader".
  const patchGL = (proto) => {
    if (!proto) return;
    const original = proto.getParameter;
    const patched = function getParameter(parameter) {
      if (parameter === 37445) return '__WEBGL_VENDOR__';    // UNMASKED_VENDOR_WEBGL
      if (parameter === 37446) return '__WEBGL_RENDERER__';  // UNMASKED_RENDERER_WEBGL
      return Reflect.apply(original, this, arguments);
    };
    native.set(patched, true);
    proto.getParameter = patched;
  };
  patchGL(window.WebGLRenderingContext && WebGLRenderingContext.prototype);
  patchGL(window.WebGL2RenderingContext && WebGL2RenderingContext.prototype);

  // 7. Cores. This box has 2; report what a desktop commonly has.
  if (navigator.hardwareConcurrency < 4) {
    define(Object.getPrototypeOf(navigator), 'hardwareConcurrency', () => 8);
  }
})();
"""


def wanted(spec: dict | None) -> bool:
    """Does this app record ask for stealth? Data, not a code path per app."""
    return bool((spec or {}).get("stealth"))


def payload(version: str | None = None) -> dict:
    """Everything a caller that CANNOT import this module needs.

    The app sandbox is the one that cannot: ``app_harness.py`` is bind-mounted
    into a unit with no repo, so the overrides travel to it as data in run.json
    rather than as a second copy of this file. ``ua_template`` rather than a
    finished UA because the sandbox's Chromium is the one that must be
    described, and only it knows its own version.
    """
    return {
        "args": list(LAUNCH_ARGS),
        "ua_template": UA_TEMPLATE,
        "ua_metadata": ua_metadata(version),
        "init_js": init_script(version),
    }


def apply(context, *, version: str | None = None) -> None:
    """Arm a SERVER-launched Playwright context: the init script for every
    page it opens, and the Client-Hints override on each page before it can
    navigate.

    ``context.on("page")`` alone is NOT enough and was the bug that left
    `navigator.userAgentData.brands` reading "HeadlessChrome" with a corrected
    UA string next to it — the sync API dispatches that event
    after ``new_page()`` has already returned, so the first navigation went out
    un-overridden. Wrapping ``new_page`` makes the override happen on the
    caller's thread, before they can call ``goto``; the event handler stays on
    for popups the run never asked for.

    Call this on a server-launched context only. On a bridge context the
    browser is a person's own Chrome and already reports its true values.
    """
    context.add_init_script(init_script(version))
    meta, ua = ua_metadata(version), user_agent(version)
    # The override lives as long as the CDP session does: detaching REVERTS it
    # and the page goes back to announcing HeadlessChrome (the
    # same symptom as the event-timing bug, from the opposite end). So the
    # sessions are held here for the life of the context, not closed in a
    # finally.
    sessions: list = []
    context._echo_stealth_sessions = sessions  # keeps them off the GC

    def _override(page) -> None:
        try:
            cdp = context.new_cdp_session(page)
            cdp.send("Emulation.setUserAgentOverride",
                     {"userAgent": ua, "acceptLanguage": "en-US,en;q=0.9",
                      "platform": "Linux x86_64", "userAgentMetadata": meta})
            sessions.append(cdp)
        except Exception:  # noqa: BLE001 — an override is never worth a failed run
            pass

    for page in context.pages:
        _override(page)
    context.on("page", _override)

    original_new_page = context.new_page

    def new_page(*a, **kw):
        page = original_new_page(*a, **kw)
        _override(page)
        return page

    context.new_page = new_page


async def apply_async(context, *, version: str | None = None) -> None:
    """The async-Playwright twin of :func:`apply`, for the streamed browser
    behind the control card (``/browser-session/<slug>``).

    It exists because that surface is the one a HUMAN drives, and a
    site that refuses headless Chromium would leave them stuck. Same two
    gotchas: the CDP sessions are held for the
    life of the context (detaching reverts the override) and ``new_page`` is
    wrapped so the override lands before the caller can navigate.
    """
    await context.add_init_script(init_script(version))
    meta, ua = ua_metadata(version), user_agent(version)
    sessions: list = []
    context._echo_stealth_sessions = sessions

    async def _override(page) -> None:
        try:
            cdp = await context.new_cdp_session(page)
            await cdp.send("Emulation.setUserAgentOverride",
                           {"userAgent": ua, "acceptLanguage": "en-US,en;q=0.9",
                            "platform": "Linux x86_64", "userAgentMetadata": meta})
            sessions.append(cdp)
        except Exception:  # noqa: BLE001 — an override is never worth a failed run
            pass

    for page in context.pages:
        await _override(page)

    original_new_page = context.new_page

    async def new_page(*a, **kw):
        page = await original_new_page(*a, **kw)
        await _override(page)
        return page

    context.new_page = new_page


# ---------------------------------------------------------------------------
# THE BRIDGE PATH — a person's own Chrome, driven over CDP.
#
# Nothing here changes hardware, UA or WebGL values: the browser is the
# person's own and reports its own. This layer changes how Neo's input arrives
# and removes the markers a driver leaves, because some sites react to both:
#
#   * fill() enters a whole query in one frame; type(delay=N) sends every key
#     exactly N ms apart.
#   * click() moves the pointer straight to the exact centre of the element,
#     with a 0 ms mousedown->mouseup.
#   * goto("/s?k=...") on every item skips the site's own search box.
#   * Driver markers in the main world (ChromeDriver's ``cdc_*`` globals,
#     Playwright's ``__playwright*`` / ``__pw*`` bindings) when present.
#   * A 520x380 parked window gives a desktop browser a phone-sized viewport.
#
# So the bridge layer is (1) an init script that only removes markers and
# never adds a value, and (2) :class:`Human`, input with varied timing:
# lognormal inter-key intervals, slower at word boundaries and
# after punctuation, faster on common digraphs, the occasional corrected
# typo; Bezier pointer paths to a random point inside the target with a
# hover dwell and a press duration; wheel scrolling in uneven steps.
# ---------------------------------------------------------------------------

BRIDGE_INIT_JS = r"""
(() => {
  try {
    // Markers only. Never add a value.
    for (const k of Object.getOwnPropertyNames(window)) {
      if (/^\$?cdc_|^__playwright|^__pw[A-Z_]|^__webdriver|^_Selenium_IDE/.test(k)) {
        try { delete window[k]; } catch (e) {}
      }
    }
    for (const k of Object.getOwnPropertyNames(document)) {
      if (/^\$?cdc_|^\$wdc_|^__webdriver/.test(k)) {
        try { delete document[k]; } catch (e) {}
      }
    }
    // Only if the browser itself reports automation (a bridge Chrome started
    // with --enable-automation). A false is left as it is.
    if (navigator.webdriver === true) {
      Object.defineProperty(Object.getPrototypeOf(navigator), 'webdriver',
        { get: () => false, configurable: true });
    }
  } catch (e) {}
})();
"""

# A parked recorded window must stay composited (see park_page_window), but a
# 520x380 viewport is phone-sized. Stealth runs park at a
# laptop size instead; still in a corner, still never minimized.
BRIDGE_PARK_SIZE: tuple[int, int] = (1180, 780)


def apply_bridge_page(page) -> None:
    """Arm ONE page this run opened on a bridge Chrome. Page-scoped on
    purpose: on the owner's real profile the context is theirs, and the tabs
    they open themselves while a run is attached are none of our business."""
    try:
        page.add_init_script(BRIDGE_INIT_JS)
    except Exception:  # noqa: BLE001 — never fail a run over a marker
        pass


import math as _math  # noqa: E402
import random as _random  # noqa: E402
import time as _time  # noqa: E402

_FAST_DIGRAPHS = {"th", "he", "in", "er", "an", "re", "on", "at", "en", "nd",
                  "ti", "es", "or", "te", "of", "ed", "is", "it", "al", "ar",
                  "st", "to", "nt", "ng", "se", "ha", "as", "ou", "io", "le"}
_QWERTY_NEIGHBOURS = {
    "a": "qwsz", "b": "vghn", "c": "xdfv", "d": "serfcx", "e": "wsdr",
    "f": "drtgvc", "g": "ftyhbv", "h": "gyujnb", "i": "ujko", "j": "huikmn",
    "k": "jiolm", "l": "kop", "m": "njk", "n": "bhjm", "o": "iklp",
    "p": "ol", "q": "wa", "r": "edft", "s": "awedxz", "t": "rfgy",
    "u": "yhji", "v": "cfgb", "w": "qase", "x": "zsdc", "y": "tghu",
    "z": "asx",
}


class Human:
    """Varied-timing input for a Playwright page. Every interval is drawn from
    a distribution; no two runs (or two keys) share a constant.

    ``rng`` is injectable so tests can pin a seed; ``sleep`` so they need not
    wait. ``wpm`` sets the typist's centre speed and is itself jittered per
    instance, so successive runs do not even share a mean."""

    def __init__(self, *, wpm: float = 62.0, typo_rate: float = 0.025,
                 rng: _random.Random | None = None, sleep=None):
        self.rng = rng or _random.Random()
        self.sleep = sleep or _time.sleep
        self.wpm = wpm * self.rng.uniform(0.85, 1.15)
        self.typo_rate = typo_rate
        self._pos: tuple[float, float] | None = None

    # -- timing ----------------------------------------------------------
    def key_interval(self, prev: str, ch: str) -> float:
        """Seconds before typing ``ch`` after ``prev``. Lognormal around the
        typist's mean (5 chars/word), with digraph speed-ups, word-boundary
        and punctuation slow-downs, and a rare thinking pause."""
        mean = 60.0 / (self.wpm * 5.0)
        v = self.rng.lognormvariate(_math.log(mean), 0.38)
        pair = (prev + ch).lower()
        if pair in _FAST_DIGRAPHS:
            v *= self.rng.uniform(0.55, 0.8)
        if ch == " " or prev == " ":
            v *= self.rng.uniform(1.15, 1.7)
        if prev in ".,;:!?'\"-":
            v *= self.rng.uniform(1.3, 2.2)
        if ch.isupper() or ch.isdigit():
            v *= self.rng.uniform(1.1, 1.5)
        if self.rng.random() < 0.03:
            v += self.rng.uniform(0.35, 1.1)
        return max(0.028, min(v, 2.5))

    def pause(self, lo: float = 0.6, hi: float = 1.8) -> None:
        self.sleep(self.rng.uniform(lo, hi))

    def read(self, chars: int = 600) -> None:
        """Wait in proportion to ``chars`` of text."""
        self.sleep(min(6.0, 0.4 + chars / self.rng.uniform(900, 1600)))

    # -- keyboard ---------------------------------------------------------
    def plan_keys(self, text: str) -> list[tuple[str, float]]:
        """The keystroke plan: (key, delay-before) pairs, including any typo
        and its Backspace. Pure, so the timing can be tested without a page."""
        plan: list[tuple[str, float]] = []
        prev = ""
        for ch in text:
            low = ch.lower()
            if (low in _QWERTY_NEIGHBOURS and self.rng.random() < self.typo_rate):
                wrong = self.rng.choice(_QWERTY_NEIGHBOURS[low])
                plan.append((wrong, self.key_interval(prev, wrong)))
                plan.append(("Backspace", self.rng.uniform(0.18, 0.55)))
                prev = ""
            plan.append((ch, self.key_interval(prev, ch)))
            prev = ch
        return plan

    def type(self, page, selector_or_locator, text: str, *,
             clear: bool = True) -> None:
        loc = (page.locator(selector_or_locator).first
               if isinstance(selector_or_locator, str) else selector_or_locator)
        self.click(page, loc)
        if clear:
            mod = "Meta" if self._is_mac(page) else "Control"
            self.sleep(self.rng.uniform(0.12, 0.3))
            page.keyboard.press(f"{mod}+A")
            self.sleep(self.rng.uniform(0.08, 0.2))
            page.keyboard.press("Backspace")
        for key, delay in self.plan_keys(text):
            self.sleep(delay)
            if key == "Backspace":
                page.keyboard.press("Backspace")
            else:
                page.keyboard.type(key)

    @staticmethod
    def _is_mac(page) -> bool:
        try:
            return "Mac" in (page.evaluate("() => navigator.platform") or "")
        except Exception:  # noqa: BLE001
            return True

    # -- pointer ----------------------------------------------------------
    def path(self, start: tuple[float, float], end: tuple[float, float]
             ) -> list[tuple[float, float]]:
        """A cubic Bezier from ``start`` to ``end`` with randomised control
        points, eased (slow-fast-slow), and a slight overshoot-correct on
        long moves. Step count scales with distance."""
        (x0, y0), (x3, y3) = start, end
        dist = _math.hypot(x3 - x0, y3 - y0)
        spread = max(20.0, dist * 0.3)
        x1 = x0 + (x3 - x0) * self.rng.uniform(0.2, 0.4) + self.rng.uniform(-spread, spread)
        y1 = y0 + (y3 - y0) * self.rng.uniform(0.2, 0.4) + self.rng.uniform(-spread, spread)
        x2 = x0 + (x3 - x0) * self.rng.uniform(0.6, 0.8) + self.rng.uniform(-spread, spread) * 0.5
        y2 = y0 + (y3 - y0) * self.rng.uniform(0.6, 0.8) + self.rng.uniform(-spread, spread) * 0.5
        n = int(max(8, min(60, dist / self.rng.uniform(9, 16))))
        pts = []
        for i in range(1, n + 1):
            t = i / n
            t = t * t * (3 - 2 * t)  # ease in/out
            u = 1 - t
            x = u**3 * x0 + 3 * u * u * t * x1 + 3 * u * t * t * x2 + t**3 * x3
            y = u**3 * y0 + 3 * u * u * t * y1 + 3 * u * t * t * y2 + t**3 * y3
            pts.append((x + self.rng.gauss(0, 0.6), y + self.rng.gauss(0, 0.6)))
        if dist > 300 and self.rng.random() < 0.35:
            ox, oy = self.rng.uniform(3, 9), self.rng.uniform(-4, 4)
            pts.append((x3 + ox, y3 + oy))
        pts.append((x3, y3))
        return pts

    def target_point(self, box: dict) -> tuple[float, float]:
        """A point inside ``box``, biased toward (never exactly at) centre."""
        w, h = box["width"], box["height"]
        fx = min(0.85, max(0.15, self.rng.gauss(0.5, 0.14)))
        fy = min(0.8, max(0.2, self.rng.gauss(0.5, 0.12)))
        return box["x"] + w * fx, box["y"] + h * fy

    def move_to(self, page, x: float, y: float) -> None:
        start = self._pos
        if start is None:
            vp = page.viewport_size or {"width": 1000, "height": 700}
            start = (self.rng.uniform(0.3, 0.7) * vp["width"],
                     self.rng.uniform(0.3, 0.7) * vp["height"])
        for px, py in self.path(start, (x, y)):
            page.mouse.move(px, py)
            self.sleep(self.rng.uniform(0.006, 0.02))
        self._pos = (x, y)

    def scroll_into_view(self, page, loc) -> None:
        """Wheel toward the element in uneven notches, the way a trackpad or
        wheel does, rather than a jump-to-element."""
        for _ in range(25):
            box = loc.bounding_box()
            vp = self.viewport(page)
            if box is None:
                return
            top, bottom = box["y"], box["y"] + box["height"]
            left, right = box["x"], box["x"] + box["width"]
            dy = 0.0
            if not (top >= 60 and bottom <= vp["height"] - 40):
                want = (top - vp["height"] * self.rng.uniform(0.3, 0.5))
                dy = max(-480, min(480, want)) * self.rng.uniform(0.6, 1.0)
                if abs(dy) < 20:
                    dy = 40 if want > 0 else -40
            # Horizontal too: a docked side panel (Amazon's "Alexa for
            # shopping") can push a button past the right edge of a parked
            # window, and a click aimed there lands on nothing.
            dx = 0.0
            if right > vp["width"] - 8:
                dx = min(480, right - vp["width"] + self.rng.uniform(30, 90))
            elif left < 0:
                dx = max(-480, left - self.rng.uniform(30, 90))
            if dx == 0 and dy == 0:
                return
            page.mouse.wheel(dx, dy)
            self.sleep(self.rng.uniform(0.08, 0.35))

    @staticmethod
    def viewport(page) -> dict:
        """The REAL visible viewport. Over CDP to a real Chrome,
        page.viewport_size is None, and a guessed 1000x700 hides overflow."""
        try:
            vp = page.evaluate("() => ({width: document.documentElement.clientWidth"
                               " || window.innerWidth, height: window.innerHeight})")
            if vp and vp.get("width") and vp.get("height"):
                return vp
        except Exception:
            pass
        return page.viewport_size or {"width": 1000, "height": 700}

    @staticmethod
    def point_hits(page, loc, x: float, y: float) -> bool:
        """True when the element under (x, y) is ``loc`` or inside it."""
        try:
            return bool(loc.evaluate(
                "(el, p) => { const h = document.elementFromPoint(p[0], p[1]);"
                " return !!h && (h === el || el.contains(h) || h.contains(el)"
                " && h.tagName === 'LABEL'); }", [x, y]))
        except Exception:
            return False

    def click(self, page, selector_or_locator, *, timeout: float = 8000) -> None:
        loc = (page.locator(selector_or_locator).first
               if isinstance(selector_or_locator, str) else selector_or_locator)
        loc.wait_for(state="visible", timeout=timeout)
        self.scroll_into_view(page, loc)
        box = loc.bounding_box()
        if not box:
            loc.click(timeout=timeout)  # off-layout: let Playwright resolve it
            return
        x, y = self.target_point(box)
        if not self.point_hits(page, loc, x, y):
            # Try the centre before giving up on a human click; a covered or
            # off-viewport point must never be "clicked" into the void.
            x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
            if not self.point_hits(page, loc, x, y):
                loc.click(timeout=timeout)
                return
        self.move_to(page, x, y)
        self.sleep(self.rng.uniform(0.07, 0.32))  # hover dwell
        page.mouse.down()
        self.sleep(self.rng.uniform(0.045, 0.14))  # press duration
        page.mouse.up()
