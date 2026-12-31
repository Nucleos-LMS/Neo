"""The recorded-run browser card follows ONE tab.

Recurrence of an earlier task: the card showed a GitHub PR tab while the
Azure sign-in tab the human needed sat waiting in another tab of the same run.
Three causes, each pinned here:

1. ``BrowserRecorder.attach`` started a new screencast without stopping the
   old one, so every tab a run touched streamed into one manifest, each frame
   stamped with the NEWEST tab's url, and ``finish`` stopped only the last.
2. ``BridgeSession.watch`` of a tab already seen was a no-op, so an earlier
   tab could never be put back on the card.
3. ``hand_off``/``keep`` did not move the card to the tab handed to the
   human, and tabs the run opened afterwards on its own took it away.
"""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))

from neo.domain import browser_recorder as br   # noqa: E402
from neo.domain import social_browser as sb     # noqa: E402

JPEG = base64.b64encode(b"\xff\xd8fake-jpeg").decode()


# -- fakes for the recorder: a page whose context hands out CDP sessions -----

class FakeCDP:
    def __init__(self, page):
        self.page = page
        self.handlers: dict[str, list] = {}
        self.sent: list[str] = []
        self.detached = False

    def on(self, event, fn):
        self.handlers.setdefault(event, []).append(fn)

    def send(self, method, params=None):
        self.sent.append(method)

    def detach(self):
        self.detached = True

    def frame(self, n=1):
        """Chrome delivering a screencast frame on THIS session."""
        for fn in self.handlers.get("Page.screencastFrame", []):
            fn({"sessionId": n, "data": JPEG,
                "metadata": {"deviceWidth": 800, "deviceHeight": 600}})


class FakeCtx:
    def __init__(self):
        self.sessions: list[FakeCDP] = []

    def new_cdp_session(self, page):
        c = FakeCDP(page)
        self.sessions.append(c)
        page.cdp = c
        return c


class Page:
    def __init__(self, ctx, url):
        self.context, self.url, self.cdp = ctx, url, None


@pytest.fixture()
def rec(tmp_path, monkeypatch):
    monkeypatch.setattr(br.BrowserRecorder, "_announce", lambda self: None)
    r = br.BrowserRecorder(tmp_path, "onetab", min_interval=0)
    return r


def _manifest(tmp_path):
    return json.loads((tmp_path / "bw_onetab.json").read_text())


def test_attaching_b_stops_a_and_a_late_frame_is_not_written(rec, tmp_path):
    ctx = FakeCtx()
    a = Page(ctx, "https://portal.azure.com/signin")
    b = Page(ctx, "https://github.com/org/repo/pull/7")
    rec.attach(a)
    a.cdp.frame()
    rec.attach(b)
    assert "Page.stopScreencast" in a.cdp.sent, "A's screencast kept running"
    assert a.cdp.detached
    a.cdp.frame()          # A was still in flight: must not land on the card
    b.cdp.frame()
    urls = [f.get("u") for f in _manifest(tmp_path)["frames"]]
    assert urls == ["https://portal.azure.com/signin",
                    "https://github.com/org/repo/pull/7"], urls


def test_each_frame_carries_its_own_pages_url(rec, tmp_path):
    """Even a frame that races the switch is stamped with the page that
    produced it, never the recorder's newest page."""
    ctx = FakeCtx()
    a = Page(ctx, "https://a.example.com/x")
    rec.attach(a)
    a.url = "https://a.example.com/y"   # A navigates; its next frame says so
    a.cdp.frame()
    rec._page = Page(ctx, "https://elsewhere.example.com/")  # pointer moved
    a.cdp.frame()
    urls = [f.get("u") for f in _manifest(tmp_path)["frames"]]
    assert urls == ["https://a.example.com/y", "https://a.example.com/y"], urls


def test_attaching_the_same_page_twice_is_a_noop(rec):
    ctx = FakeCtx()
    a = Page(ctx, "https://a.example.com/")
    rec.attach(a)
    rec.attach(a)
    assert len(ctx.sessions) == 1
    assert "Page.stopScreencast" not in ctx.sessions[0].sent


def test_frames_after_finish_are_not_written(rec, tmp_path):
    ctx = FakeCtx()
    a = Page(ctx, "https://a.example.com/")
    rec.attach(a)
    a.cdp.frame()
    rec.finish()
    assert "Page.stopScreencast" in a.cdp.sent
    a.cdp.frame()
    m = _manifest(tmp_path)
    assert len(m["frames"]) == 1 and m["live"] is False


# -- the session: which tab the card films -----------------------------------

class SessPage:
    def __init__(self, name):
        self.name = name

    def opener(self):
        return None

    def is_closed(self):
        return False

    def __repr__(self):
        return f"<page {self.name}>"


class SessCtx:
    def new_page(self):
        return SessPage("auto")


class TrackRec:
    """Mirrors BrowserRecorder.attach: films one page; same page is a no-op."""

    def __init__(self):
        self.current = None
        self.attaches: list = []

    def attach(self, page):
        if page is not self.current:
            self.current = page
            self.attaches.append(page)
        return self

    def still(self, path):
        return True

    def finish(self, **kw):
        pass


@pytest.fixture()
def sess(monkeypatch):
    monkeypatch.setattr(sb, "_pane_auth_headers", lambda: None)
    monkeypatch.setattr(sb, "_ledger_task", lambda: None)
    s = sb.BridgeSession(browser=None, context=SessCtx(), owned_context=True,
                         device={}, recorder=TrackRec())
    sb._autowatch(s)   # the real new_page/popup hooks open_bridge installs
    return s


def test_watching_an_earlier_tab_again_puts_it_back_on_the_card(sess):
    a, b = SessPage("A"), SessPage("B")
    sess.watch(a)
    sess.watch(b)
    assert sess.recorder.current is b
    sess.watch(a)
    assert sess.recorder.current is a, "an earlier tab could not be brought back"


def test_rewatch_does_not_rewrap_screenshot(sess):
    a = SessPage("A")
    calls = []
    a.screenshot = lambda *x, **k: calls.append(1)
    sess.watch(a)
    wrapped = a.screenshot
    sess.watch(SessPage("B"))
    sess.watch(a)
    assert a.screenshot is wrapped
    a.screenshot(path="/nowhere.png")
    assert calls == [1]


def test_hand_off_pins_the_card_against_tabs_the_run_opens(sess):
    a = SessPage("A")
    sess.watch(sess._track_opened(a, claim=False), auto=True)
    sess.hand_off(a)
    opened = sess.new_page()                    # the run opens another tab
    assert sess.recorder.current is a, "an auto-opened tab stole the card"
    assert any(p is opened for p in sess._opened), "still tracked for cleanup"
    assert any(p is opened for p in sess._watched)
    b = SessPage("B")
    sess.watch(b)                               # explicit: moves the pin
    assert sess.recorder.current is b
    sess.new_page()
    assert sess.recorder.current is b, "the pin did not move with the watch"


def test_keep_pins_too(sess):
    a = sess.new_page()
    sess.keep(a)
    sess.new_page()
    assert sess.recorder.current is a


def test_without_a_pin_the_newest_opened_tab_is_shown(sess):
    sess.new_page()
    newest = sess.new_page()
    assert sess.recorder.current is newest


def test_a_closed_pinned_tab_releases_the_pin(sess):
    a = SessPage("A")
    sess.hand_off(a)
    a.is_closed = lambda: True
    nxt = sess.new_page()
    assert sess.recorder.current is nxt


def test_a_snapshot_after_finish_is_not_written(rec, tmp_path):
    """The live gate alone (no screencast involved): a finished run does not
    grow, whatever path a frame takes."""
    ctx = FakeCtx()
    a = Page(ctx, "https://a.example.com/")
    a.screenshot = lambda **kw: b"\xff\xd8snap"
    rec.attach(a)
    rec.finish()
    rec.snapshot(a)
    assert _manifest(tmp_path)["frames"] == []


def test_the_pin_moves_with_an_explicit_watch(sess):
    """After watch(B) the pin is B, not the old hand-off tab: closing A does
    not free the card for the next auto-opened tab."""
    a, b = SessPage("A"), SessPage("B")
    sess.hand_off(a)
    sess.watch(b)
    a.is_closed = lambda: True
    sess.new_page()
    assert sess.recorder.current is b


def test_a_tab_that_refuses_cdp_leaves_the_current_filming_alone(rec, tmp_path):
    """Cold review: attach used to stop A before opening B's
    session, so a closed B left nothing filming."""
    ctx = FakeCtx()
    a = Page(ctx, "https://a.example.com/")
    rec.attach(a)

    class DeadCtx:
        def new_cdp_session(self, page):
            raise RuntimeError("Target closed")

    with pytest.raises(RuntimeError):
        rec.attach(Page(DeadCtx(), "https://gone.example.com/"))
    assert "Page.stopScreencast" not in a.cdp.sent
    a.cdp.frame()
    assert [f.get("u") for f in _manifest(tmp_path)["frames"]] == ["https://a.example.com/"]


def test_without_a_pin_an_explicit_watch_yields_to_the_next_opened_tab(sess):
    """By design: only hand_off pins. An explicit watch shows the tab now; the
    next tab the run opens is newer and takes the card, as before."""
    a = SessPage("A")
    sess.watch(a)
    nxt = sess.new_page()
    assert sess.recorder.current is nxt


class PopupCtx(SessCtx):
    def __init__(self):
        self.handlers = {}

    def on(self, event, fn):
        self.handlers.setdefault(event, []).append(fn)


def test_a_popup_does_not_steal_a_pinned_card(monkeypatch):
    monkeypatch.setattr(sb, "_pane_auth_headers", lambda: None)
    monkeypatch.setattr(sb, "_ledger_task", lambda: None)
    ctx = PopupCtx()
    s = sb.BridgeSession(browser=None, context=ctx, owned_context=True,
                         device={}, recorder=TrackRec())
    sb._autowatch(s)
    a = s.new_page()
    s.hand_off(a)
    popup = SessPage("popup")
    popup.opener = lambda: a
    for fn in ctx.handlers["page"]:
        fn(popup)
    assert s.recorder.current is a
    assert any(p is popup for p in s._opened), "popup still tracked for cleanup"


def test_autorecord_follow_switches_the_one_filmed_page(tmp_path, monkeypatch):
    """browser_autorecord.follow no longer stops the old screencast itself;
    attach does, so following B stops A."""
    from neo.domain import browser_autorecord as bar
    monkeypatch.setattr(br.BrowserRecorder, "_announce", lambda self: None)
    monkeypatch.setattr(bar, "attachments_dir", lambda: tmp_path)
    monkeypatch.setattr(bar, "_state", {"rec": None, "page": None, "manual": False,
                                        "busy": False, "failed": False})
    ctx = FakeCtx()
    a = Page(ctx, "https://a.example.com/")
    b = Page(ctx, "https://b.example.com/")
    bar.follow(a)
    bar.follow(b)
    assert "Page.stopScreencast" in a.cdp.sent
    rec = bar._state["rec"]
    assert rec._page is b and rec._cdp is b.cdp
    a.cdp.frame()
    b.cdp.frame()
    assert [f.get("u") for f in rec.frames] == ["https://b.example.com/"]
