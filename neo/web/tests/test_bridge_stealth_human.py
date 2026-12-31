"""Input on the bridge path has varied timing, and the bridge init script
removes automation markers without changing any other value."""
import random
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]

from neo.domain import browser_stealth as bs  # noqa: E402


def _human(seed=7, **kw):
    return bs.Human(rng=random.Random(seed), sleep=lambda s: None, **kw)


def test_keystroke_intervals_are_not_constant():
    h = _human(typo_rate=0.0)
    plan = h.plan_keys("blue notebook with ruled pages")
    delays = [d for _, d in plan]
    assert len(set(round(d, 4) for d in delays)) > len(delays) * 0.8
    assert statistics.pstdev(delays) > 0.02
    assert all(0.028 <= d <= 3.0 for d in delays)


def test_typed_text_is_exact_after_typo_corrections():
    h = _human(seed=3, typo_rate=0.3)
    out = []
    for key, _ in h.plan_keys("wooden desk lamp"):
        if key == "Backspace":
            out.pop()
        else:
            out.append(key)
    assert "".join(out) == "wooden desk lamp"
    assert any(k == "Backspace" for k, _ in h.plan_keys("wooden desk lamp"))


def test_two_typists_differ():
    a = [d for _, d in _human(1, typo_rate=0).plan_keys("tofu")]
    b = [d for _, d in _human(2, typo_rate=0).plan_keys("tofu")]
    assert a != b


def test_pointer_path_ends_on_target_and_is_not_straight():
    h = _human()
    pts = h.path((10, 10), (500, 300))
    assert pts[-1] == (500, 300)
    assert len(pts) >= 8
    # not collinear: some point deviates from the straight line
    dev = max(abs((300 - 10) * (x - 10) - (500 - 10) * (y - 10)) for x, y in pts)
    assert dev > 1000


def test_target_point_inside_box_and_not_dead_centre():
    h = _human()
    box = {"x": 100, "y": 50, "width": 80, "height": 30}
    pts = [h.target_point(box) for _ in range(50)]
    assert all(100 <= x <= 180 and 50 <= y <= 80 for x, y in pts)
    assert any(abs(x - 140) > 1 or abs(y - 65) > 1 for x, y in pts)


def test_bridge_script_scrubs_only():
    js = bs.BRIDGE_INIT_JS
    assert "cdc_" in js and "__playwright" in js
    # never changes hardware or identity values
    for forbidden in ("userAgent", "WEBGL", "plugins", "hardwareConcurrency",
                      "platform"):
        assert forbidden not in js
    # webdriver is only touched when the browser itself says true
    assert "navigator.webdriver === true" in js


class _Mouse:
    def __init__(self): self.events = []
    def move(self, x, y): self.events.append(("move", x, y))
    def down(self): self.events.append(("down",))
    def up(self): self.events.append(("up",))
    def wheel(self, dx, dy): self.events.append(("wheel", dx, dy))


class _Page:
    """A 900px-wide viewport (what a parked window leaves once a side panel
    docks), with no Playwright viewport_size, as over CDP to a real Chrome."""
    viewport_size = None
    def __init__(self): self.mouse = _Mouse()
    def evaluate(self, js, *a): return {"width": 900, "height": 700}


class _Loc:
    def __init__(self, box, hits):
        self.box, self.hits, self.clicked = box, hits, False
    def wait_for(self, **kw): pass
    def bounding_box(self): return self.box
    def evaluate(self, js, arg): return self.hits
    def click(self, **kw): self.clicked = True


def test_click_never_fires_into_the_void():
    """A button can sit past the right edge: the human click then presses on
    nothing while the step still reports success."""
    h = _human()
    h.sleep = lambda *_: None
    page, loc = _Page(), _Loc({"x": 950, "y": 300, "width": 120, "height": 30}, hits=False)
    h.click(page, loc)
    assert loc.clicked, "must fall back to a real element click"
    assert ("down",) not in page.mouse.events
    assert any(e[0] == "wheel" and e[1] > 0 for e in page.mouse.events), "should scroll right first"


def test_click_on_a_visible_target_is_a_human_press():
    h = _human()
    h.sleep = lambda *_: None
    page, loc = _Page(), _Loc({"x": 300, "y": 300, "width": 120, "height": 30}, hits=True)
    h.click(page, loc)
    assert not loc.clicked
    assert ("down",) in page.mouse.events and ("up",) in page.mouse.events
