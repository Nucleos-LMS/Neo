"""The landing stylesheet's at-rules nest the way they read.

An ``@media (max-width: 760px)`` block in
``neo/web/static/echo-landing/styles.css`` was never closed, so the aurora,
glass and dark-mode rules written after it applied only on phones, and the
desktop page never got them. Browsers forgive a missing ``}`` at end of
file, so nothing looked broken. These tests pin the braces and the scope.
"""
from __future__ import annotations

import re
from pathlib import Path

CSS = (Path(__file__).resolve().parents[3]
       / "neo" / "web" / "static" / "echo-landing" / "styles.css")

import pytest

# The landing page assets are not part of the public source tree.
pytestmark = pytest.mark.skipif(not CSS.exists(), reason="landing assets are not in the source export")


def _blocks(text: str):
    """Yield (selector_or_prelude, enclosing at-rule preludes, body, depth_ok).

    A tiny brace walker: comments and strings removed, then every ``{`` opens
    the prelude written before it. Raises if the braces don't balance.
    """
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"'[^'\n]*'|\"[^\"\n]*\"", "''", text)
    stack: list[tuple[str, int]] = []
    out = []
    start = 0
    for i, ch in enumerate(text):
        if ch == "{":
            prelude = text[start:i].strip().split(";")[-1].strip()
            stack.append((prelude, i + 1))
            start = i + 1
        elif ch == "}":
            if not stack:
                raise AssertionError(f"unmatched '}}' at offset {i}")
            prelude, body_start = stack.pop()
            parents = [p for p, _ in stack]
            out.append((prelude, parents, text[body_start:i]))
            start = i + 1
    if stack:
        raise AssertionError(f"unclosed block(s): {[p for p, _ in stack]}")
    return out


def _rules():
    return _blocks(CSS.read_text(encoding="utf-8"))


def test_braces_balance():
    _rules()  # raises on an unclosed or stray brace


def test_glass_and_aurora_apply_at_every_width():
    """The backdrop + glass rules must not sit inside any max-width query."""
    pinned = {".page-aurora", ".page-aurora > span",
              ".screen-frame.glass-panel, .phone-frame",
              ".screen-frame.glass-panel", "#tasks figcaption.glass-callout",
              ".dl-card", ".footer-links a"}
    seen = set()
    for prelude, parents, _body in _rules():
        if prelude in pinned and not any("prefers-reduced" in p for p in parents):
            narrow = [p for p in parents if "max-width" in p]
            if not narrow:
                seen.add(prelude)
    assert seen == pinned, f"only phone-scoped: {sorted(pinned - seen)}"


def test_aurora_orbs_are_blurred_glass_frames_have_backdrop():
    rules = {(p, tuple(par)): b for p, par, b in _rules()}
    assert "filter: blur(" in rules[(".page-aurora > span", ())]
    assert "backdrop-filter: blur(" in rules[(".screen-frame.glass-panel, .phone-frame", ())]


def test_reduced_motion_stops_the_aurora():
    hits = [b for p, par, b in _rules()
            if par == ["@media (prefers-reduced-motion: reduce)"]
            and ".page-aurora" in p and ".hero-stage::before" in p]
    assert hits and "animation: none" in hits[0]


def test_reduced_transparency_drops_the_glass():
    hits = [(p, b) for p, par, b in _rules()
            if par == ["@media (prefers-reduced-transparency: reduce)"]
            and "backdrop-filter: none" in b]
    covered = " ".join(p for p, _ in hits)
    for sel in (".nav", ".screen-frame", ".phone-frame", ".dl-card",
                "glass-callout", ".glass-tile", ".pill-row li"):
        assert sel in covered, sel
    assert all("background: var(--solid-surface" in b for _, b in hits)


DARK = "@media (prefers-color-scheme: dark)"


def test_dark_mode_open_source_chips_do_not_keep_the_light_fill():
    """Light ink on the light sheet's near-white chip could not be read."""
    hits = [b for p, par, b in _rules()
            if par == [DARK] and p == "#open-source .pill-row li"]
    assert hits and "background:" in hits[-1]


def test_dark_mode_black_logos_are_inverted_by_a_rule_that_wins():
    """``#apps .logo-strip img`` sets a filter too; without the id the invert
    lost to it and the GitHub mark stayed black on navy."""
    hits = [p for p, par, b in _rules() if par == [DARK] and "invert(1)" in b]
    assert hits
    for prelude in hits:
        for sel in prelude.split(","):
            assert sel.strip().startswith("#apps .logo-strip img["), sel


def test_reduced_transparency_open_source_chips_match_their_ink():
    hits = [b for p, par, b in _rules()
            if par == ["@media (prefers-reduced-transparency: reduce)"]
            and p == "#open-source .pill-row li"]
    assert hits and "var(--solid-surface) !important" in hits[0]
