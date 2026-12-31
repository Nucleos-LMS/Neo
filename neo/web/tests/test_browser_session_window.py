"""The streamed browser window: where it says it is, and how a finger works.

The window must name the device it runs on, and a finger must be able to
scroll as well as zoom.

WHERE: the page said "This is a real browser running on Neo" no matter what,
but `runtime=auto` picks the machine at CONNECT time — the person's own Mac over the
desktop bridge when it is up, a browser on the server when it is not. That
difference decides what the site sees and where the password is typed, and
the window was silent about it.

SCROLL: on a touchscreen there was no scroll at ALL. One finger was a remote
mouse drag (which selects text), two fingers zoomed the LOCAL canvas, `wheel`
only exists on a desktop pointer, and `touch-action: none` on the canvas
suppressed the browser's own scrolling on top of that. Anything below the
fold was unreachable.
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT.parent))

from neo.web.routes import browser_session as bs  # noqa: E402

_JS = (_ROOT.parents[1] / "neo" / "web" / "static" / "browser_session.js").read_text()
_HTML = (_ROOT / "templates" / "browser_session.html").read_text()


# --- where is this browser, really ---------------------------------------

def test_a_bridge_run_reports_the_device_it_is_on():
    w = bs._where(True, {"label": "Owners-Mac-mini.local", "device_id": "mini-1"})
    assert (w["where"], w["device"]) == ("device", "Owners-Mac-mini.local")
    # The per-device key the pane files this stream's tabs under.
    assert (w["device_id"], w["dev"]) == ("mini-1", "desktop:mini-1")


def test_a_server_run_says_so_and_names_no_device():
    w = bs._where(False, {"label": "Owners-Mac-mini.local"})
    assert (w["where"], w["device"], w["dev"]) == ("server", "", "server")


def test_the_fallback_is_reported_as_server_not_as_the_device_it_wanted():
    """`auto` resolves a device, fails to reach it, and lands here. Reporting
    the device it ASKED for would be exactly backwards: the user would read
    "on your Mac" while using the browser on the server."""
    assert bs._where(False, {"label": "Owners-MacBook-Air.local"})["where"] == "server"


def test_a_device_run_with_no_label_still_says_device():
    """Degrade to a vaguer truth, never to the opposite one — the password is
    still being typed on their machine."""
    for bad in ({}, None, {"label": ""}):
        assert bs._where(True, bad)["where"] == "device"


def test_the_window_renders_where_and_the_hint_is_no_longer_hardcoded():
    assert 'id="bs-where"' in _HTML
    assert 'id="bs-hint-where"' in _HTML
    # the old unconditional claim is gone
    assert "real browser running on Neo" not in _HTML
    assert "showWhere(msg.where, msg.device)" in _JS


# --- a finger scrolls -----------------------------------------------------

def test_a_touch_drag_sends_wheel_to_the_remote_page():
    assert 'touch.mode = "scroll"' in _JS
    assert 'send({ t: "wheel", nx: n.nx, ny: n.ny, dx: -dx / sc, dy: -dy / sc });' in _JS


def test_the_scroll_delta_is_converted_out_of_screen_pixels():
    """At 2x pinch zoom an unconverted delta scrolls twice as far as the
    finger moved, which reads as the page fighting you."""
    assert "function screenScale()" in _JS
    assert "r.height / vh" in _JS


def test_a_touch_does_not_press_the_remote_page_before_its_meaning_is_known():
    """The press used to go out on pointerdown, which is why a drag selected
    text instead of scrolling. It must now be deferred to the tap, the hold,
    or not sent at all."""
    down = _JS[_JS.index('canvas.addEventListener("pointerdown"'):]
    down = down[:down.index('canvas.addEventListener("pointermove"')]
    # the only unconditional press left in pointerdown is the mouse one
    assert 'ev.pointerType === "mouse"' in down
    assert down.count("beginPress(") == 2  # mouse branch + the hold timer


def test_a_tap_still_clicks():
    assert 'if (mode === null) {' in _JS
    tap = _JS[_JS.index("if (mode === null) {"):]
    for part in ('a: "move"', 'a: "down"', 'a: "up"'):
        assert part in tap[:600], part


def test_a_held_finger_still_drags_so_a_captcha_slider_survives():
    assert "HOLD_MS" in _JS
    assert 'touch.mode = "press";' in _JS


def test_a_scroll_gesture_never_releases_a_press_it_never_took():
    assert 'if (mode === "scroll") return;' in _JS


def test_a_second_finger_cancels_the_pending_touch():
    """Otherwise the hold timer fires mid-pinch and presses the page."""
    down = _JS[_JS.index('canvas.addEventListener("pointerdown"'):]
    down = down[:down.index('canvas.addEventListener("pointermove"')]
    assert "cancelTouch();" in down


def test_the_mouse_path_keeps_its_immediate_press():
    """Deferring on a desktop would break click-drag (selection, sliders),
    and a mouse has a wheel already — there is nothing to disambiguate."""
    assert 'if (ev.pointerType === "mouse") {' in _JS
