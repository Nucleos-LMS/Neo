"""A browser automation records itself, or the person who asked can't watch.

If any browser automation is happening as part of a job, the thread should
show it as a live card and record it, every time.

Recording was three separate things a script had to remember — construct a
``BrowserRecorder``, ``attach`` it, ``finish`` it — and any one of them being
forgotten produced the same symptom: a browser moving on the user's screen
with no player in the thread. ``browser_recorder`` already fixed the half of
it that it owns (the card posts itself from ``__init__``). These tests pin the
other half: you cannot get a bridge browser WITHOUT getting the recording.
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

    def opener(self):
        return self._opener


class FakeContext:
    def __init__(self):
        self.handlers: dict[str, list] = {}
        self.pages: list[FakePage] = []

    def new_page(self):
        p = FakePage()
        self.pages.append(p)
        return p

    def on(self, event, fn):
        self.handlers.setdefault(event, []).append(fn)

    def emit(self, event, *a):
        for fn in self.handlers.get(event, []):
            fn(*a)


class FakeBrowser:
    def __init__(self):
        self.contexts = [FakeContext()]

    def new_context(self, **kw):
        return FakeContext()

    def close(self):
        pass


class FakePW:
    def __init__(self):
        self.browser = FakeBrowser()
        self.chromium = SimpleNamespace(connect_over_cdp=lambda ws, timeout=None: self.browser)


class FakeRecorder:
    """Stands in for BrowserRecorder: records what it was asked to film."""
    made: list["FakeRecorder"] = []

    def __init__(self, attachments_dir, run_id, title=None, **kw):
        self.dir, self.run, self.title = Path(attachments_dir), run_id, title
        self.attached: list = []
        self.finished: list[dict] = []
        FakeRecorder.made.append(self)

    def attach(self, page):
        self.attached.append(page)
        return self

    def still(self, path):
        self.stills = getattr(self, "stills", [])
        self.stills.append(str(path))
        return True

    def finish(self, video=None, *, outcome="done", error=None):
        self.finished.append({"outcome": outcome, "error": error, "video": video})


@pytest.fixture()
def wired(monkeypatch, tmp_path):
    FakeRecorder.made = []
    monkeypatch.setattr(sb, "_bridge_ws_endpoint", lambda cdp: "ws://tunnel/devtools")
    monkeypatch.setattr(dv, "runtime_for", lambda r, device_id=None: {
        "device_id": "mac-1", "label": "Alex's Mac", "cdp_url": "https://t.example",
        "owner_email": ALEX, "requester": ALEX, "is_owner": True})
    from neo.domain import browser_recorder as br
    monkeypatch.setattr(br, "BrowserRecorder", FakeRecorder)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "attachments").mkdir()
    return FakePW()


def test_connecting_is_enough_to_arm_the_card(wired, tmp_path):
    """No script wrote a line about recording — the card still exists.

    The recorder posts its own player card when it is constructed, so the run
    is watchable from the moment the bridge is open, before the first page.
    """
    sess = sb.open_bridge(wired, requester=ALEX)
    assert sess is not None
    assert sess.recorder is not None, "a bridge browser arrives with its recording"
    assert len(FakeRecorder.made) == 1
    assert FakeRecorder.made[0].dir == tmp_path / "attachments"


def test_the_ordinary_way_of_opening_a_tab_is_recorded(wired):
    """Every existing caller says ``sess.context.new_page()``. That is filmed."""
    sess = sb.open_bridge(wired, requester=ALEX)
    page = sess.context.new_page()
    assert sess.recorder.attached == [page], "the page nobody asked to record is recorded"


def test_a_popup_is_recorded_but_the_humans_own_tab_is_not(wired):
    """On the owner's real profile the page event also fires for HIS tabs.

    A checkout popping its 3-D Secure window is part of the run. The tab Alex
    opens next to it is his life, and filming that into a task thread would be
    a leak, not a feature. Ours has an opener we already record; his does not.
    """
    sess = sb.open_bridge(wired, requester=ALEX)
    ours = sess.context.new_page()
    popup, his_own = FakePage(opener=ours), FakePage(opener=None)
    sess.context.emit("page", popup)
    sess.context.emit("page", his_own)
    assert popup in sess.recorder.attached
    assert his_own not in sess.recorder.attached


def test_an_adopted_tab_is_watched_once(wired):
    """``watch()`` is the one line adoption needs, and it is idempotent."""
    sess = sb.open_bridge(wired, requester=ALEX)
    already_open = FakePage()
    sess.watch(already_open)
    sess.watch(already_open)
    assert sess.recorder.attached == [already_open]


def test_finish_closes_the_card_and_does_not_double_fire(wired):
    sess = sb.open_bridge(wired, requester=ALEX)
    rec = sess.recorder
    sess.finish(outcome="failed", error="checkout 500")
    sess.finish()
    assert rec.finished == [{"outcome": "failed", "error": "checkout 500", "video": None}]
    assert sess.recorder is None


def test_a_dead_run_still_closes_its_card(wired, monkeypatch):
    """A script that crashes without finishing must not leave a 'live' card."""
    registered: list = []
    monkeypatch.setattr(sb.atexit, "register",
                        lambda fn, *a: registered.append((fn, a)))
    sess = sb.open_bridge(wired, requester=ALEX)
    assert registered, "the finish is armed at exit, not left to the script"
    fn, args = registered[-1]
    fn(*args)
    assert sess.recorder.finished, "exiting flips the card out of live"


def test_run_id_is_shared_across_steps_of_one_task(wired, tmp_path):
    """Four back-to-back steps are one sequence, so they are one card.

    One task stacked four serial cards for four steps of the same job. The
    default id comes from the task workspace, so steps collapse onto one
    player unless a caller deliberately names a different run.
    """
    first = sb.open_bridge(wired, requester=ALEX)
    second = sb.open_bridge(wired, requester=ALEX)
    assert first.recorder.run == second.recorder.run
    named = sb.open_bridge(wired, requester=ALEX, run_id="separate-job")
    assert named.recorder.run == "separate-job"


def test_opting_out_is_possible_but_not_the_default(wired):
    assert sb.open_bridge(wired, requester=ALEX, record=False).recorder is None
    assert FakeRecorder.made == []


def test_a_broken_recorder_never_breaks_the_automation(wired, monkeypatch):
    """Recording is a courtesy. It may not cost the user the actual work."""
    from neo.domain import browser_recorder as br

    class Exploding(FakeRecorder):
        def attach(self, page):
            raise RuntimeError("no CDP for you")

    monkeypatch.setattr(br, "BrowserRecorder", Exploding)
    sess = sb.open_bridge(wired, requester=ALEX)
    page = sess.context.new_page()      # must not raise
    assert page is not None


def test_a_scripts_screenshot_of_a_recorded_page_is_a_still(wired):
    """page.screenshot(path=…) on a watched page registers the still with the
    run (the super admin: checkpoints belong on the player's timeline, not
    posted as photos in the thread). A pathless screenshot — the recorder's
    own snapshot(), a bytes capture — registers nothing."""
    calls = []

    class ShotPage(FakePage):
        def screenshot(self, **kw):
            calls.append(kw)
            return b"\x89PNG"

    sess = sb.open_bridge(wired, requester=ALEX)
    page = sess.watch(ShotPage())

    page.screenshot(path="attachments/step1.png")
    page.screenshot(type="jpeg", quality=60)

    assert len(calls) == 2, "the real screenshot still runs"
    assert getattr(sess.recorder, "stills", []) == ["attachments/step1.png"]
