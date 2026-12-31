"""Automation must never minimize a window a human is using.

Someone typing in their own browser while automation runs must not have that
window minimized under them. Root cause: on the owner's real Chrome profile the bridge's
``context`` is the ONE browser context shared by every window already open on
their desktop. ``context.new_page()`` (plain ``Target.createTarget``) can
land the new tab in whatever window CDP picks — the frontmost one, i.e. the
one the person is actively typing in — and the very next line,
``minimize_page_window``, minimized it.

Two fixes, both covered here:

1. ``BridgeSession``'s wrapped ``new_page`` opens automation pages in their
   OWN fresh window on the owner's shared profile (never on an isolated
   context built for a shared device — there's no human tab in it to begin
   with).
2. ``minimize_page_window`` now refuses outright to minimize a window that
   holds any OTHER page target — a backstop for any path that still hands it
   a page sitting in a shared window.
"""
from __future__ import annotations

import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))

from neo.domain import social_browser as sb  # noqa: E402


# --- fakes: a browser-level CDP session that knows about OTHER targets ----

class _FakeBrowserCDP:
    def __init__(self, target_windows: dict, fail_on=()):
        """``target_windows``: targetId -> windowId, for every PAGE target
        currently open in the (fake) browser, including ones this run never
        opened."""
        self.target_windows = target_windows
        self.fail_on = set(fail_on)
        self.sent = []
        self.detached = False

    def send(self, method, params=None):
        if method in self.fail_on:
            raise RuntimeError(f"refused: {method}")
        self.sent.append((method, params or {}))
        if method == "Target.getTargets":
            return {"targetInfos": [
                {"targetId": tid, "type": "page"}
                for tid in self.target_windows
            ]}
        if method == "Browser.getWindowForTarget":
            tid = params["targetId"]
            return {"windowId": self.target_windows[tid]}
        if method == "Browser.setWindowBounds":
            return {}
        return {}

    def detach(self):
        self.detached = True


class _FakePageCDP:
    """The page-scoped CDP session ``page.context.new_cdp_session(page)``
    hands back — distinct from the browser-level session."""
    def __init__(self, window_id, target_id, states=None):
        self.window_id = window_id
        self.target_id = target_id
        self.states = states if states is not None else []
        self.detached = False

    def send(self, method, params=None):
        if method == "Browser.getWindowForTarget":
            return {"windowId": self.window_id}
        if method == "Target.getTargetInfo":
            return {"targetInfo": {"targetId": self.target_id}}
        if method == "Browser.setWindowBounds":
            self.states.append(params["bounds"].get("windowState"))
            return {}
        raise RuntimeError(f"unexpected: {method}")

    def detach(self):
        self.detached = True


class _FakeContext:
    def __init__(self, page_cdp):
        self._page_cdp = page_cdp
        self.browser = None

    def new_cdp_session(self, page):
        return self._page_cdp


class _FakeBrowser:
    def __init__(self, target_windows: dict, fail_on=()):
        self._target_windows = target_windows
        self._fail_on = fail_on
        self.sessions: list[_FakeBrowserCDP] = []

    def new_browser_cdp_session(self):
        s = _FakeBrowserCDP(self._target_windows, fail_on=self._fail_on)
        self.sessions.append(s)
        return s


class _FakePage:
    def __init__(self, window_id, target_id, target_windows, fail_on=()):
        page_cdp = _FakePageCDP(window_id, target_id)
        self.context = _FakeContext(page_cdp)
        self.browser = _FakeBrowser(target_windows, fail_on=fail_on)


# --- minimize_page_window: the backstop -----------------------------------

def test_refuses_to_minimize_a_window_holding_a_foreign_tab():
    # Window 9 holds OUR page (T-ours) and a tab we never opened (T-human).
    page = _FakePage(window_id=9, target_id="T-ours",
                     target_windows={"T-ours": 9, "T-human": 9})
    assert sb.minimize_page_window(page, page.browser) is False
    # Never even asked Chrome to change the window state.
    assert page.context._page_cdp.states == []


def test_minimizes_a_window_that_is_exclusively_ours():
    page = _FakePage(window_id=9, target_id="T-ours",
                     target_windows={"T-ours": 9, "T-other": 5})
    assert sb.minimize_page_window(page, page.browser) is True
    assert page.context._page_cdp.states == ["minimized"]


def test_fails_closed_when_the_check_cannot_be_run():
    # No browser handle at all -> can't verify -> must refuse, not assume.
    page = _FakePage(window_id=9, target_id="T-ours", target_windows={})
    page.browser = None
    page.context.browser = None
    assert sb.minimize_page_window(page, None) is False


def test_a_lookup_failure_on_an_unrelated_target_does_not_block_us():
    # Browser.getWindowForTarget fails for some OTHER background target
    # (e.g. an extension service worker) -- that must not itself prevent
    # minimizing a window that is genuinely ours alone.
    class _PartialFailCDP(_FakeBrowserCDP):
        def send(self, method, params=None):
            if method == "Browser.getWindowForTarget" and \
                    params.get("targetId") == "T-noisy":
                raise RuntimeError("no such target")
            return super().send(method, params)

    class _PartialFailBrowser(_FakeBrowser):
        def new_browser_cdp_session(self):
            s = _PartialFailCDP(self._target_windows)
            self.sessions.append(s)
            return s

    page = _FakePage(window_id=9, target_id="T-ours",
                     target_windows={"T-ours": 9, "T-noisy": 5})
    page.browser = _PartialFailBrowser({"T-ours": 9, "T-noisy": 5})
    assert sb.minimize_page_window(page, page.browser) is True


# --- BridgeSession.new_page: owner's shared profile gets its own window ---

class _FakeBridgeContext:
    """A context whose ``new_page()`` simulates real Chrome: a plain
    ``new_page()`` lands in whatever window is "frontmost" (the human's);
    only a ``Target.createTarget`` with ``newWindow: True`` gets a fresh one.
    """
    def __init__(self):
        self.plain_pages: list[str] = []
        self.handlers: dict[str, list] = {}
        self._expect_armed = False
        self._next_new_window_page = None

    def new_page(self):
        self.plain_pages.append("landed-in-humans-window")
        return "landed-in-humans-window"

    def on(self, event, fn):
        self.handlers.setdefault(event, []).append(fn)

    class _ExpectPage:
        def __init__(self, outer):
            self.outer = outer

        def __enter__(self):
            self.outer._expect_armed = True
            return self

        def __exit__(self, *a):
            return False

        @property
        def value(self):
            return self.outer._next_new_window_page

    def expect_page(self, timeout=None):
        return self._ExpectPage(self)


class _FakeBridgeBrowserCDP:
    def __init__(self, ctx):
        self.ctx = ctx
        self.sent = []

    def send(self, method, params=None):
        self.sent.append((method, params or {}))
        if method == "Target.createTarget" and (params or {}).get("newWindow"):
            assert self.ctx._expect_armed, \
                "must be inside context.expect_page() when creating the target"
            self.ctx._next_new_window_page = "own-fresh-window"
        return {}

    def detach(self):
        pass


class _FakeBridgeBrowser:
    def __init__(self, ctx):
        self.ctx = ctx

    def new_browser_cdp_session(self):
        return _FakeBridgeBrowserCDP(self.ctx)


def _session(owned_context: bool):
    ctx = _FakeBridgeContext()
    browser = _FakeBridgeBrowser(ctx)
    sess = sb.BridgeSession(browser=browser, context=ctx,
                            owned_context=owned_context, device={})
    sb._autowatch(sess)
    return sess, ctx


def test_owners_shared_profile_opens_a_new_window_not_the_frontmost_one():
    sess, ctx = _session(owned_context=False)
    page = sess.context.new_page()
    assert page == "own-fresh-window", \
        "the owner's one shared context must never reuse context.new_page()"
    assert ctx.plain_pages == [], \
        "plain new_page() was never called -- it would land in the human's window"


def test_isolated_context_for_a_shared_device_uses_the_plain_path():
    # No human tab exists in a freshly-created isolated context, so there is
    # nothing to protect here -- the plain path is fine and cheaper.
    sess, ctx = _session(owned_context=True)
    page = sess.context.new_page()
    assert page == "landed-in-humans-window"  # i.e. the context's own new_page()
    assert ctx.plain_pages == ["landed-in-humans-window"]


def test_new_window_path_falls_back_on_cdp_failure_without_recursing():
    class _FailingBrowser:
        def new_browser_cdp_session(self):
            raise RuntimeError("CDP unavailable")

    ctx = _FakeBridgeContext()
    sess = sb.BridgeSession(browser=_FailingBrowser(), context=ctx,
                            owned_context=False, device={})
    sb._autowatch(sess)
    page = sess.context.new_page()
    assert page == "landed-in-humans-window"
    assert ctx.plain_pages == ["landed-in-humans-window"]
