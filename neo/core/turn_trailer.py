"""The ONE parser for the metadata trailer Neo appends to a reply.

A reply ends with machine lines, each on its own line:

    [TOOLS: gmail, calendar]
    [SUMMARY: one line about the task]
    [TITLE: Short Thread Name]
    [BLOCKED: the decision needed]   (optional)

Only those lines, in the TRAILING block of the reply, are metadata. The same
syntax anywhere else (mid-prose, inside an inline code span, inside a fenced
code block, quoted back to the user) is prose: it is never parsed and never
stripped from what the person reads.

Previously, every surface used ``re.search`` / ``re.sub`` over the whole
reply. A reply that explained the trailer in an inline code span had its
example's "…" stored as the thread title, and the example itself cut out of
the visible sentence. The trailing-block rule is what the prompt already
promised ("at the VERY END of every reply"); this makes the parser keep it.

Tolerated after/between the trailer lines: blank lines, and card marker
lines (``[DRAFT_CARD: {...}]``, ``[CONNECT_CARD: {...}]``, ...), including a
card whose JSON spans several lines. Card markers are LEFT in the text for the
card parsers; only the metadata lines are removed. Order is free.

Pure stdlib, no Neo imports: the triage job, the email channel and the web
app all load it from different working directories.
"""
from __future__ import annotations

import re

META_KEYS = ("TOOLS", "SUMMARY", "TITLE", "BLOCKED")

# One metadata marker. The value never crosses a line or a closing bracket.
_ITEM_RE = re.compile(r"\[(TOOLS|SUMMARY|TITLE|BLOCKED):[ \t]*([^\]\n]*)\]", re.I)
# A line made only of metadata markers (usually one; two on a line is tolerated).
_META_LINE_RE = re.compile(
    r"^[ \t]*(?:\[(?:TOOLS|SUMMARY|TITLE|BLOCKED):[^\]\n]*\][ \t]*)+\r?$", re.I)
# The start of a card / tool marker line: ``[DRAFT_CARD:``, ``[TOOL_CALL:`` ...
_CARD_START_RE = re.compile(r"^[ \t]*\[[A-Z][A-Z0-9_]*:")
# How far back a multi-line card marker may begin.
_CARD_MAX_LINES = 400


def _card_block_start(lines: list[str], end: int) -> int | None:
    """If ``lines[end]`` closes a card marker (one line or several), the index
    of the line it starts on; else None. Metadata lines are not cards."""
    if not lines[end].rstrip().endswith("]"):
        return None
    lo = max(0, end - _CARD_MAX_LINES)
    for j in range(end, lo - 1, -1):
        ln = lines[j]
        if _CARD_START_RE.match(ln) and not _META_LINE_RE.match(ln):
            return j
        if j != end and not ln.strip():
            # A card's JSON has no blank lines in it.
            return None
    return None


def split(text: str) -> tuple[str, dict[str, str]]:
    """``(visible_text, meta)``. ``meta`` maps TOOLS/SUMMARY/TITLE/BLOCKED to
    the raw value of the FIRST such line in the trailing block; keys the
    trailer does not carry are absent. ``visible_text`` is ``text`` with ONLY
    those trailing metadata lines removed, then stripped."""
    if not text:
        return "", {}
    lines = text.split("\n")
    drop: list[int] = []
    i = len(lines) - 1
    while i >= 0:
        ln = lines[i]
        if not ln.strip():
            i -= 1
            continue
        if _META_LINE_RE.match(ln):
            drop.append(i)
            i -= 1
            continue
        j = _card_block_start(lines, i)
        if j is not None:
            i = j - 1
            continue
        break
    if not drop:
        return text.strip(), {}
    meta: dict[str, str] = {}
    for k in sorted(drop):
        for m in _ITEM_RE.finditer(lines[k]):
            meta.setdefault(m.group(1).upper(), m.group(2).strip())
    gone = set(drop)
    kept = [ln for n, ln in enumerate(lines) if n not in gone]
    return "\n".join(kept).strip(), meta


def strip(text: str) -> str:
    """``text`` minus its trailing metadata lines."""
    return split(text)[0]


def has_meaning(value: str | None) -> bool:
    """A title/summary with no letter or digit ("…", "...", "-") is not one."""
    return bool(value) and any(ch.isalnum() for ch in value)
