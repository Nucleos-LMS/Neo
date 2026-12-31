"""A bridge run closes the tabs it opened, or the device drowns in them.

Leftover windows bog a background machine down, so a run has to clean up after
itself. ``sess.finish()`` alone only stops the recording and
``close_bridge(sess, None)`` closes nothing. If every script has to remember
``page.close()`` itself, the ones that forget pile tabs onto the bridge Chrome
until the CDP WebSocket wedges.

These tests pin the new contract: the SESSION owns its tabs. Everything a run
opens closes with the run; a tab meant to be left for the human is declared
with ``keep()``; a tab the human opened themselves is never touched.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))

from neo.core import devices as dv          # noqa: E402
from neo.domain import social_browser as sb   # noqa: E402

ALEX = "alex@example.com"


class FakePage:
    def __init__(self, opener=None):
        self._opener = opener
        self.closed = False

    def opener(self):
        return self._opener

    def close(self):
        self.closed = True

    def is_closed(self):
        return self.closed


class FakeContext:
    def __init__(self):
        self.handlers: dict[str, list] = {}
        self.pages: list[FakePage] = []
        self.closed = False

    def new_page(self):
        p = FakePage()
        self.pages.append(p)
        return p

    def on(self, event, fn):
        self.handlers.setdefault(event, []).append(fn)

    def emit(self, event, *a):
        for fn in self.handlers.get(event, []):
            fn(*a)

    def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self):
        self.contexts = [FakeContext()]

    def new_context(self, **kw):
        return FakeContext()

    def close(self):
        pass


@pytest.fixture()
def wired(monkeypatch, tmp_path):
    monkeypatch.setattr(sb, "_bridge_ws_endpoint",
                        lambda cdp: "ws://tunnel/devtools")
    monkeypatch.setattr(dv, "runtime_for", lambda r, device_id=None: {
        "device_id": "mac-1", "label": "Alex's Mac",
        "cdp_url": "https://t.example",
        "owner_email": ALEX, "requester": ALEX, "is_owner": True})
    monkeypatch.chdir(tmp_path)
    (tmp_path / "attachments").mkdir()
    browser = FakeBrowser()
    return SimpleNamespace(chromium=SimpleNamespace(
        connect_over_cdp=lambda ws, timeout=None: browser))


def test_finish_closes_the_tabs_the_run_opened(wired):
    """The CLAUDE.md pattern — new_page, work, finish — leaks nothing."""
    sess = sb.open_bridge(wired, requester=ALEX, record=False)
    a = sess.context.new_page()
    b = sess.context.new_page()
    sess.finish()
    assert a.closed and b.closed, "finish() sweeps the run's own tabs"


def test_close_bridge_with_no_page_still_sweeps(wired):
    """``close_bridge(sess, None)`` was the leak: it closed nothing."""
    sess = sb.open_bridge(wired, requester=ALEX, record=False)
    p = sess.context.new_page()
    sb.close_bridge(sess, None)
    assert p.closed


def test_kept_tab_survives_as_the_deliverable(wired):
    """A checkout page opened FOR the human stays; the scratch tab goes."""
    sess = sb.open_bridge(wired, requester=ALEX, record=False)
    scratch = sess.context.new_page()
    checkout = sess.context.new_page()
    sess.keep(checkout)
    sess.finish()
    assert scratch.closed
    assert not checkout.closed, "keep() exempts the deliverable tab"


def test_a_popup_of_ours_is_swept_the_humans_tab_is_not(wired):
    """Popups our pages spawn are ours to close; a tab the human opened
    alongside (no opener of ours) must never be touched."""
    sess = sb.open_bridge(wired, requester=ALEX, record=False)
    ours = sess.context.new_page()
    popup = FakePage(opener=ours)
    humans = FakePage(opener=None)
    sess.context.emit("page", popup)
    sess.context.emit("page", humans)
    sess.finish()
    assert popup.closed, "the popup our page spawned closes with the run"
    assert not humans.closed, "the human's own tab is never ours to close"


def test_sweep_is_idempotent_and_skips_already_closed(wired):
    sess = sb.open_bridge(wired, requester=ALEX, record=False)
    p = sess.context.new_page()
    p.close()
    assert sess.close_opened() == 0, "an already-closed page is not recounted"
    assert sess.close_opened() == 0, "second sweep is a no-op"
    sess.finish()  # must not raise either


def test_adopted_tab_is_not_auto_closed(wired):
    """watch() on a pre-existing tab records it but does NOT claim it —
    whether an adopted tab closes is the adopter's call."""
    sess = sb.open_bridge(wired, requester=ALEX, record=False)
    adopted = FakePage()
    sess.watch(adopted)
    sess.finish()
    assert not adopted.closed


def test_gc_tool_spares_chrome_pages_and_keeps(tmp_path):
    sys.path.insert(0, str(_REPO / "tools"))
    import bridge_tab_gc as gc  # noqa: PLC0415

    tabs = [
        {"type": "page", "id": "1", "url": "https://shop.example/cart",
         "title": "Cart"},
        {"type": "page", "id": "2", "url": "chrome://newtab", "title": ""},
        {"type": "page", "id": "3", "url": "https://app.vendor.example/x",
         "title": "Sign in | Vendor"},
        {"type": "iframe", "id": "4", "url": "https://x.example", "title": ""},
    ]
    doomed = gc.targets_to_close(tabs, keep=["vendor"])
    assert [t["id"] for t in doomed] == ["1"], \
        "chrome:// and kept matches are spared; non-page targets ignored"
