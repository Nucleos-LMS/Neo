"""The hand-back narration must not park on top of the login form.

Caught on a recorded run of the Connect wizard against real
Salesforce: the streamed sign-in window opened, Neo narrated "Sign in the
way you normally would…", and that sentence went through ``setStatus`` —
whose ``.bs-status`` box is absolutely positioned at 50%/50% of the canvas
with no timeout and no ``pointer-events: none``. Salesforce's username field
is also at the centre of the page, so the one thing the person had to do next
was behind an opaque panel that also ate the tap.

Lifecycle messages (starting / connecting / saving / failed) still belong in
that centre box — nothing is interactive then. Anything said WHILE the page
is live belongs in ``.bs-note``: bottom-anchored, click-through, self-clearing.
"""
from __future__ import annotations

from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_JS = (_ROOT.parents[1] / "neo" / "web" / "static" / "browser_session.js").read_text()
_CSS = (_ROOT.parents[1] / "neo" / "web" / "static" / "browser_session.css").read_text()
_HTML = (_ROOT / "templates" / "browser_session.html").read_text()


def test_needs_human_narration_does_not_use_the_centre_status_box():
    line = next(l for l in _JS.splitlines() if 'needs_human' in l and 'msg.message' in l)
    assert "setNote(" in line, line
    assert "setStatus(" not in line, line


def test_the_note_element_exists_and_clears_itself():
    assert 'id="bs-note"' in _HTML
    assert 'getElementById("bs-note")' in _JS
    # A narration that never goes away is the same bug one layer down.
    body = _JS.split("function setNote(text) {")[1].split("\n  }")[0]
    assert "setTimeout" in body and "hidden" in body


def test_both_overlays_are_click_through():
    # Whatever is drawn over the canvas, a tap must reach the page under it.
    for sel in (".bs-status {", ".bs-note {"):
        block = _CSS.split(sel)[1].split("}")[0]
        assert "pointer-events: none" in block, sel


def test_cache_busting_version_moved_with_the_assets():
    # A cached v7/v1 pair would ship the fix to nobody. Pinned to literals on
    # purpose: failing here is the REMINDER to bump the template when you
    # change the asset, so raise these in the same commit as the asset edit.
    assert "browser_session.js?v=14" in _HTML
    assert "browser_session.css?v=7" in _HTML
