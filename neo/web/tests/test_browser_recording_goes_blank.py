"""A minimized window cannot be filmed — so a recorded run stops minimizing.

When this goes wrong a run's
card holds exactly ONE frame, and it is blank white. The cause was two
lines of every run script:

    page = sess.context.new_page()      # wrapped -> rec.attach() -> startScreencast
    sb.minimize_page_window(page)       # "don't steal my screen"

Chrome only emits ``Page.screencastFrame`` for COMPOSITED frames, and a
minimized macOS window is not composited. The recorder caught the blank
about:blank page in the second between those lines, and then nothing for the
rest of the run — while ``note()`` kept appending captions, so the manifest
looked alive.

Measured over the bridge, identical workload, only the window state differing:

    visible    55 frames
    minimized   3 frames
    restored   23 frames

And there is no capture path to fall back on: ``Page.captureScreenshot``
against a minimized window NEVER RETURNS (this is also the real cause of the
"screenshots over the bridge hang" folklore), and ``fromSurface: false`` is
refused outright by headful Chrome. Nor is an off-screen origin an option —
parking a window at left=-2400 closed the target. So the window stays on
screen, small, in a corner.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]

from neo.domain import browser_recorder as br  # noqa: E402
from neo.domain import social_browser as sb  # noqa: E402


# --- fakes ----------------------------------------------------------------

class _FakeCDP:
    def __init__(self, window=None, fail_on=()):
        self.sent = []
        self.window = window or {"windowId": 7}
        self.fail_on = set(fail_on)

    def send(self, method, params=None):
        if method in self.fail_on:
            raise RuntimeError(f"refused: {method}")
        self.sent.append((method, params or {}))
        if method == "Browser.getWindowForTarget":
            return self.window
        if method == "Target.getTargetInfo":
            return {"targetInfo": {"targetId": "T1"}}
        return {}

    def on(self, *a):
        pass

    def detach(self):
        pass

    def bounds(self):
        """Every geometry rectangle this session was asked to set."""
        return [p["bounds"] for m, p in self.sent
                if m == "Browser.setWindowBounds" and "width" in p.get("bounds", {})]

    def states(self):
        return [p["bounds"].get("windowState") for m, p in self.sent
                if m == "Browser.setWindowBounds"]


class _FakeContext:
    def __init__(self, cdp):
        self._cdp = cdp
        self.browser = None

    def new_cdp_session(self, page):
        return self._cdp


class _FakePage:
    def __init__(self, cdp, screen=(1440, 877, 0, 23)):
        self.context = _FakeContext(cdp)
        self._screen = screen
        self.shots = []

    def evaluate(self, _js):
        return list(self._screen)

    def screenshot(self, **kw):
        self.shots.append(kw)
        return b"\xff\xd8jpegbytes"


# --- park_page_window: on-screen, small, state-normalised -----------------

def test_parking_puts_the_window_wholly_on_screen():
    cdp = _FakeCDP()
    page = _FakePage(cdp, screen=(1440, 877, 0, 23))
    assert sb.park_page_window(page) is True
    (rect,) = cdp.bounds()
    assert rect["left"] >= 0 and rect["top"] >= 23
    assert rect["left"] + rect["width"] <= 1440
    assert rect["top"] + rect["height"] <= 23 + 877


def test_parking_normalises_the_state_before_setting_geometry():
    # Chrome refuses a rectangle on a minimized/maximized window, so the run
    # that heals a BLIND recording would otherwise fail exactly when needed.
    cdp = _FakeCDP()
    sb.park_page_window(_FakePage(cdp))
    assert cdp.states()[0] == "normal"


def test_parking_never_asks_for_an_off_screen_origin_on_a_tiny_screen():
    # left=-2400 closed the target on a Mac mini. A window larger
    # than the screen must still be placed at a non-negative origin.
    cdp = _FakeCDP()
    page = _FakePage(cdp, screen=(400, 300, 0, 0))
    assert sb.park_page_window(page, size=(520, 380)) is True
    (rect,) = cdp.bounds()
    assert rect["left"] >= 0 and rect["top"] >= 0
    assert rect["width"] <= 400 and rect["height"] <= 300


def test_parking_is_best_effort_and_never_raises():
    cdp = _FakeCDP(fail_on={"Browser.getWindowForTarget", "Target.getTargetInfo"})
    assert sb.park_page_window(_FakePage(cdp)) is False


def test_parking_survives_a_page_with_no_screen_metrics():
    class _NoScreen(_FakePage):
        def evaluate(self, _js):
            raise RuntimeError("no screen")

    cdp = _FakeCDP()
    assert sb.park_page_window(_NoScreen(cdp)) is True
    (rect,) = cdp.bounds()
    assert rect["left"] >= 0 and rect["top"] >= 0


# --- stash_window: the choice a script should not have to make ------------

def _session(recorder):
    s = sb.BridgeSession.__new__(sb.BridgeSession)
    s.recorder = recorder
    s.browser = None
    return s


def test_a_recorded_run_parks_its_window_instead_of_minimizing(monkeypatch):
    calls = []
    monkeypatch.setattr(sb, "park_page_window", lambda *a, **k: calls.append("park") or True)
    monkeypatch.setattr(sb, "minimize_page_window", lambda *a, **k: calls.append("min") or True)
    assert _session(object()).stash_window(object()) == "parked"
    assert calls == ["park"]


def test_an_unrecorded_run_still_minimizes(monkeypatch):
    # Nothing to film: the tidier move for the person is still the right one.
    calls = []
    monkeypatch.setattr(sb, "park_page_window",
                        lambda *a, **k: calls.append("park") or True)
    monkeypatch.setattr(sb, "minimize_page_window",
                        lambda *a, **k: calls.append("min") or True)
    assert _session(None).stash_window(object()) == "minimized"
    assert calls == ["min"]


def test_parking_failure_falls_back_to_minimizing(monkeypatch):
    monkeypatch.setattr(sb, "park_page_window", lambda *a, **k: False)
    monkeypatch.setattr(sb, "minimize_page_window", lambda *a, **k: True)
    assert _session(object()).stash_window(object()) == "minimized"


# --- the recorder notices it has gone blind -------------------------------

def _rec(tmp_path, page):
    r = br.BrowserRecorder(tmp_path, run_id="r1", title="t")
    r._page = page
    r._live = True
    return r


def test_a_blind_recording_heals_itself_on_the_next_step(tmp_path, monkeypatch):
    parked = []
    monkeypatch.setattr(sb, "park_page_window", lambda p, *a, **k: parked.append(p) or True)
    page = _FakePage(_FakeCDP())
    r = _rec(tmp_path, page)
    r._last_frame_at = time.monotonic() - (br.STALL_SECS + 1)
    r.note("step two")
    assert parked == [page]
    assert any("filming resumed" in n["label"] for n in r.notes)


def test_a_healthy_recording_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(sb, "park_page_window",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("touched")))
    r = _rec(tmp_path, _FakePage(_FakeCDP()))
    r._last_frame_at = time.monotonic()      # frames are arriving
    r.note("step two")
    assert [n["label"] for n in r.notes] == ["step two"]


def test_the_window_is_only_un_hidden_once(tmp_path, monkeypatch):
    # A run that deliberately re-hides its window is not fought over.
    parked = []
    monkeypatch.setattr(sb, "park_page_window", lambda *a, **k: parked.append(1) or True)
    r = _rec(tmp_path, _FakePage(_FakeCDP()))
    for _ in range(3):
        r._last_frame_at = time.monotonic() - (br.STALL_SECS + 1)
        r.note("step")
    assert len(parked) == 1


def test_a_recording_that_cannot_be_healed_says_so_in_the_manifest(tmp_path, monkeypatch):
    # Honesty matters more than the heal: a white card that claims to be a
    # recording is what cost an earlier task seventeen useless players.
    import json
    monkeypatch.setattr(sb, "park_page_window", lambda *a, **k: False)
    r = _rec(tmp_path, _FakePage(_FakeCDP()))
    r._last_frame_at = time.monotonic() - (br.STALL_SECS + 1)
    r.note("step")
    m = json.loads((Path(tmp_path) / r.manifest_name).read_text())
    assert m["capture_stalled"] is True
    assert any("cannot be filmed" in n["label"] for n in m["notes"])


def test_a_healthy_manifest_is_not_flagged_as_stalled(tmp_path):
    import json
    r = _rec(tmp_path, _FakePage(_FakeCDP()))
    r.note("step")
    m = json.loads((Path(tmp_path) / r.manifest_name).read_text())
    assert m["capture_stalled"] is False


# --- the fallback snapshot cannot wedge a run -----------------------------

def test_the_fallback_snapshot_is_time_boxed(tmp_path):
    # page.screenshot() against a minimized window never returns; an un-timed
    # snapshot would hang the whole run trying to rescue one frame.
    page = _FakePage(_FakeCDP())
    r = _rec(tmp_path, page)
    r.snapshot(page)
    assert page.shots[0]["timeout"] == br.SNAPSHOT_TIMEOUT_MS
