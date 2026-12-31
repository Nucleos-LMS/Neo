"""Thread and Home cards are CLEAR glass over colour, never a tinted slab.

Avery: "The Neo cards still don't look very glassy" / "And same for
mine, maybe it's just not glassy enough?". The card rule filled every card with
a 52%-opaque navy over a flat navy page, so the blur had nothing to show; and
the dark rule listed `.thread-glass .chat-bubble` WITHOUT the theme qualifier,
so light mode painted the dark fill on every message bubble.

Source-shape gate (same convention as test_top_bar_is_shared.py):
  * every selector in a dark-theme glass rule is theme-qualified;
  * the card fill stays see-through (every fill alpha <= 0.10; it was 0.52,
    then 0.42 — Avery: "can we still make the glass more clear?");
  * the backdrop blur stays light (<= 3px; 18px frosted it over, 6px still read frosted).
Avery asked to keep the thread's own background and the blue tint, so this
pins transparency, not a colour.
"""
from __future__ import annotations

import re
from pathlib import Path

_SRC = Path(__file__).resolve().parents[3] / "web" / "src"
_CSS = (_SRC / "styles" / "index.css").read_text()
_BLOCK = _CSS[_CSS.index("/* CLEAR GLASS FOR THREAD"):_CSS.index("/* GLASS LOGOS")]


def _rules():
    for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", _BLOCK):
        sels = [s.strip() for s in re.sub(r"/\*.*?\*/", "", m.group(1), flags=re.S).split(",")]
        yield [s for s in sels if s and not s.startswith("@media")], m.group(2)


def test_dark_glass_rules_qualify_every_selector():
    dark = [sels for sels, _ in _rules() if any(":root" in s for s in sels)]
    assert dark, "no dark-theme glass rules found"
    for sels in dark:
        bare = [s for s in sels if not s.startswith(":root")]
        assert not bare, f"dark glass rule leaks into light mode via {bare}"


def _layers(bg: str):
    """Split a background value into its top-level gradient layers."""
    out, depth, cur = [], 0, ""
    for ch in bg.split(":", 1)[1]:
        depth += ch == "("
        depth -= ch == ")"
        if ch == "," and depth == 0:
            out.append(cur.strip()); cur = ""
        else:
            cur += ch
    return out + [cur.strip()]


def _is_sheen(layer: str) -> bool:
    """A highlight layer that fades to fully transparent (alpha 0) partway
    across, like the app-icon glass. It lights one corner; it is not a fill."""
    return bool(re.search(r"/\s*0\)\s*\d+%", layer))


def test_card_fill_is_clear_not_a_tinted_slab():
    for sels, body in _rules():
        if not any(".chat-bubble" in s for s in sels):
            continue
        for bg in re.findall(r"background(?:-color)?:[^;]*", body):
            for layer in _layers(bg):
                if _is_sheen(layer):
                    stop = int(re.search(r"/\s*0\)\s*(\d+)%", layer).group(1))
                    assert stop <= 50, f"sheen covers {stop}% of the card, that is a fill: {layer}"
                    continue
                for a in re.findall(r"/\s*([0-9.]+)\)", layer):
                    assert float(a) <= 0.10, f"card fill alpha {a} is a slab, not glass: {layer}"


def test_backdrop_blur_is_light_enough_to_see_through():
    blurs = re.findall(r"backdrop-filter:\s*blur\((\d+(?:\.\d+)?)px\)", _CSS[_CSS.index("/* CLEAR GLASS FOR THREAD"):])
    assert blurs, "no glass blur found"
    for b in blurs[:8]:
        assert float(b) <= 3, f"blur {b}px frosts the glass over"


def _fill_rgbs(dark: bool):
    out = []
    for sels, body in _rules():
        if not any(".chat-bubble" in s for s in sels):
            continue
        if any(":root" in s for s in sels) != dark:
            continue
        for bg in re.findall(r"background(?:-color)?:[^;]*", body):
            for layer in _layers(bg):
                if not _is_sheen(layer):
                    out += [tuple(map(int, m)) for m in re.findall(r"rgb\((\d+) (\d+) (\d+) /", layer)]
    return out


def _light_body():
    for sels, body in _rules():
        if any(".chat-bubble" in s for s in sels) and not any(":root" in s for s in sels) and "background" in body:
            return body
    raise AssertionError("light glass rule not found")


def test_dark_card_lifts_off_the_page():
    """Avery: 'lighten the bg on dark mode for the cards'."""
    dark = _fill_rgbs(True)
    assert dark, "dark glass fill not found"
    for rgb in dark:
        assert sum(rgb) / 3 > 160, f"dark-mode card tint {rgb} darkens instead of lifting"


def test_light_card_is_clear_glass_with_a_contrasting_edge():
    """Avery, round 6: the navy shade 'just looks like a dull gray
    overlay ... clearer glass but with more contrast, like the clear glass
    effect on some of the Neo app icons'. So light mode is a clear WHITE pane
    (never grey/navy fill) and the contrast lives on the edge: a dark hairline
    border plus a lift shadow, the way the app-icon glass reads on a white page."""
    light = _fill_rgbs(False)
    assert light, "light glass fill not found"
    for rgb in light:
        assert sum(rgb) / 3 > 230, f"light-mode card fill {rgb} is a grey overlay, not clear glass"
    body = _light_body()
    border = re.search(r"border-color:\s*rgb\((\d+) (\d+) (\d+) /\s*([0-9.]+)\)", body)
    assert border, "light glass needs an rgb() border edge"
    r, g, b, a = (*map(int, border.groups()[:3]), float(border.group(4)))
    assert (r + g + b) / 3 < 96 and a >= 0.12, f"light edge rgb({r} {g} {b} / {a}) is too faint to see the card"
    shadow = body[body.index("box-shadow"):]
    assert re.search(r"inset 0 1px 0 rgb\(255 255 255", shadow), "light glass lost its bright top rim"
    assert re.search(r"(?<!inset )0 \d+px \d+px -?\d+px rgb\(10 26 47 / 0\.(2|3)", shadow), "light glass lost its lift shadow"


def test_every_thread_card_wears_the_glass():
    """Avery ("this card as well should be using the glass look ...
    all the cards should use the same styling"): the credential-saved card
    painted its own green wash and kept a plain outline, because the glass
    rule only matched `.rounded-card.bg-paper`. Every top-level card in a
    thread (`ml-12 ... rounded-card ... shadow-soft`) must either be a plain
    `bg-paper` card or opt in with `thread-card`, and the CSS must glass it."""
    assert ".thread-glass .thread-card" in _BLOCK, "glass rule lost .thread-card"
    misses = []
    for f in sorted((_SRC / "components" / "live").glob("*.tsx")):
        if ".test." in f.name:
            continue
        for m in re.finditer(r"className=\{?['\"`]([^'\"`]*)", f.read_text()):
            cls = m.group(1).split()
            if "ml-12" in cls and "rounded-card" in cls and "shadow-soft" in cls:
                if "bg-paper" not in cls and "thread-card" not in cls:
                    misses.append(f"{f.name}: {m.group(1)[:70]}")
    assert not misses, "thread cards skipping the glass: " + "; ".join(misses)
