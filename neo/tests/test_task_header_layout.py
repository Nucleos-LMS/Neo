"""Task header layout — one meta line, one status pill, nothing truncated.

The header went through three bad rounds: controls overlapping the meta row,
the fix truncating the title to half the page, and the counter-fix putting
five un-shrinkable children on one row so the whole app scrolled sideways.
Round 4 is ALEX'S OWN SPEC (from a screenshot of staging):

  - ONE status pill: "working" (the StatusCycler icons) with presence as a
    dot inside it — no separate "Thinking"/"Online" pill saying the same thing
  - the meta line does not wrap to a second line
  - title and summary WRAP, never truncate
  - "6 tools" + icons fit on one line

The overflow lesson is structural: anything sharing a row must be able to
SHRINK (min-w-0 + truncate) — labels give way, the page never does.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

_TSX = (Path(__file__).resolve().parents[2] / "web" / "src"
        / "components" / "TaskHeader.tsx")


@pytest.fixture(scope="module")
def src() -> str:
    return _TSX.read_text()


def test_one_status_pill_no_separate_presence(src: str):
    assert "function LivePresence" not in src, (
        "presence is a dot INSIDE StatusPill now, not a second pill"
    )
    assert "StatusPill status={status} live={live}" in src.replace("<", "")


def test_presence_dot_lives_inside_the_pill(src: str):
    pill = src.split("function StatusPill")[1]
    assert "thinking: 'bg-echo'" in pill
    assert "animate-ping" in pill, "thinking keeps its pulse"
    assert "StatusCycler" in pill, "the fun icons stay (Alex kept them)"


def test_meta_line_does_not_wrap(src: str):
    m = re.search(r'<div className="mb-1 flex([^"]*)"', src)
    assert m and "flex-wrap" not in m.group(1), (
        "one line — the working pill must not drop underneath"
    )
    assert "min-w-0" in m.group(1)


def test_model_picker_is_on_the_meta_line_and_shrinkable(src: str):
    # The controls moved off the meta line onto the tools line
    # ("tools-line controls"); what is pinned is the right-aligned
    # cluster that carries the picker, wherever that row is.
    cluster = re.search(r'<span className="ml-auto flex ([^"]*)">(.*?)</span>\s*\n\s*</div>',
                        src, re.S)
    assert cluster and "<ModelPicker" in cluster.group(2), "the model picker left the controls cluster"
    # The cluster itself keeps shrink-0 (TaskHeader.tsx explains why: it never
    # gives width back to the tools strip, which scrolls/truncates on its
    # own); the PICKER inside it is what shrinks, asserted below.
    assert "shrink-0" in cluster.group(1).split(), "right-aligned and never squeezed by the tools strip"
    picker = src.split("function ModelPicker")[1]
    assert '<span className="truncate max-[430px]:hidden">{label}</span>' in picker, (
        "the MODEL NAME gives way, never the page: truncate when tight, "
        "icon-only under 430px (even spacing)"
    )
    assert "'inline-flex h-9 min-w-0 items-center" in picker, (
        "36px phone hit box, but still min-w-0 so the pill can shrink"
    )


_COMMENTS = re.compile(r"//[^\n]*|\{/\*.*?\*/\}", re.DOTALL)


def test_title_and_summary_wrap_never_truncate(src: str):
    code = _COMMENTS.sub(" ", src)  # prose about the old bug is not markup
    h1 = code.split("<h1")[1].split(">")[0]
    assert "truncate" not in h1 and "break-words" in h1
    summary = code.split("Edit summary")[1].split(">")[0]
    assert "truncate" not in summary and "break-words" in summary


def test_tools_strip_is_one_line():
    tools = (_TSX.parent / "ToolsUsed.tsx").read_text()
    assert "whitespace-nowrap" in tools
    assert "flex-nowrap" in tools


def test_everything_sharing_the_meta_row_can_shrink_or_is_tiny(src: str):
    """The structural rule from the overflow: fixed-width children on a shared
    row must be short labels; anything long is min-w-0 + truncate."""
    meta = src.split('className="mb-1 flex')[1].split("</div>")[0]
    assert meta.count("shrink-0") >= 4  # #id, dots, source: short, fixed
    assert "min-w-0" in meta            # the picker: long, shrinkable
