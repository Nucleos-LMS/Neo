"""The pinned task header must be ONE opaque navy slab, top to bottom.

Alex (iPad): "the fade keeps reappearing on the iPad for the
header". Sampling his screenshots found three different colours stacked in the
top 340px — the iOS status bar painting --color-canvas (#0A1A2F), the title bar
painting --glass-strong (#0F1C30), and the channels/participants strip painting
a TRANSLUCENT .glass-bar, through which scrolled message text ghosted. The
strip gets taller the more participants a thread has (the chips wrap to 2-3
rows on a tablet), which is why it reads as a fade on iPad and a sliver on a
phone.

These assert the source, because there is no DOM test harness for the SPA and
the symptom is pure CSS.
"""
import re
from pathlib import Path

import pytest

SPA = Path(__file__).resolve().parents[2] / "web" / "src"
TOKENS = SPA / "styles" / "tokens.css"
INDEX_CSS = SPA / "styles" / "index.css"
CHAT = SPA / "pages" / "TaskChatPage.tsx"


@pytest.fixture(scope="module")
def chat_src() -> str:
    return CHAT.read_text()


def _blocks(css: str) -> list[str]:
    """Each `:root`-ish declaration block that defines --color-canvas."""
    out = []
    for m in re.finditer(r"--color-canvas:\s*([#\w()/ .]+?);", css):
        out.append(m.group(1).strip())
    return out


def test_header_colour_matches_canvas_in_every_theme():
    """A header navy that differs from the canvas draws a seam right under the
    OS clock: with the black-translucent meta tag gone, iOS paints the status
    bar from the body background, which IS --color-canvas."""
    css = TOKENS.read_text()
    canvases = _blocks(css)
    strongs = [m.strip() for m in re.findall(r"--glass-strong:\s*([#\w()/ .]+?);", css)]
    assert canvases and strongs, "tokens.css stopped defining the header colours"
    assert len(canvases) == len(strongs), (
        f"every --color-canvas needs a matching --glass-strong: "
        f"{canvases} vs {strongs}"
    )
    for canvas, strong in zip(canvases, strongs):
        assert strong.lower() == canvas.lower(), (
            f"--glass-strong {strong} != --color-canvas {canvas}; the task "
            "header will show a seam against the iOS status bar"
        )


def test_header_material_has_no_backdrop_filter():
    """.glass-header is SOLID. A backdrop-filter there lets content ghost
    through the title bar and stacks with iOS's own status-bar blur."""
    rule = re.search(r"\.glass-header\s*\{(.*?)\}", INDEX_CSS.read_text(), re.S)
    assert rule, ".glass-header rule disappeared from index.css"
    body = rule.group(1)
    assert "backdrop-filter" not in body, (
        f".glass-header must not blur — found: {body.strip()}"
    )


# Avery picked variant 5 of the combos grid:
# the band became ONE glass slab -- the blur lives on the sticky wrapper only
# and the header + the sharing row inside are tint-only. What the
# rule protected against (two separately-blurred panes with a seam, and a
# wrapping chip block tall enough to read through) is what these now pin.


def _band(chat_src: str) -> str:
    start = chat_src.index("ref={headerWrapRef}")
    end = chat_src.index("Single scroll container", start)
    band = re.sub(r"/\*.*?\*/", "", chat_src[start:end], flags=re.S)
    return re.sub(r"^\s*//[^\n]*", "", band, flags=re.M)


def test_channels_and_participants_row_is_solid_not_glass(chat_src):
    """The channels/participants row lives INSIDE the one slab: tint-only,
    never its own blurred pane, and one line that never wraps."""
    row = re.search(
        r'<div data-hdr-chips="" className="([^"]*)">\s*(?:\{/\*.*?\*/\}\s*)?'
        r'<div className="([^"]*)">\s*<div[^>]*>\s*<ConnectedChannels',
        chat_src, re.S,
    )
    assert row, "the channels/participants row moved — re-pin this test"
    assert not re.search(r"glass-|backdrop-blur", row.group(1)), (
        f"the sharing row grew its own glass pane ({row.group(1)}) — that is "
        "the two-pane seam scrolled text ghosts through"
    )
    assert "flex-nowrap" in row.group(2), "the chip row wraps again — a tall band reads through"


def test_nothing_in_the_sticky_header_block_is_translucent(chat_src):
    """Belt: the whole pinned band is ONE blurred pane — .glass-bar exactly
    once, on the sticky wrapper, and no second blur anywhere inside it."""
    band = _band(chat_src)
    assert band.count("glass-bar") == 1, (
        "a second translucent .glass-bar crept into the pinned header band"
    )
    wrapper = re.search(r"className=\{clsx\('([^']*)'", band)
    assert wrapper and "glass-bar" in wrapper.group(1) and "sticky" in wrapper.group(1), (
        "the one blur must sit on the sticky wrapper itself"
    )
    assert "backdrop-blur" not in band
