"""The card footer must let long, unbreakable text fit inside the card.

There is no JS test runner in this repo, so this guards the CSS contract at
the source level. That is worth doing here because this one footer has now
regressed three times, each time hiding a CONTROL:

  1. pills crushed below their own labels while a send was in progress
  2. the fix inherited `whitespace-nowrap` onto prose, and `justify-end`
     pushed "Approve & ship" off the left edge
  3. prose could wrap but still could not FIT: the gate reports a refusal as
     a pytest node id, one ~90-character token with no space in it. A flex
     item defaults to `min-width:auto`, so the footer could not shrink below
     that token and again spilled left, taking the first half of the sentence
     and the "Ask Neo to resolve" button out of the card

The invariant: text in a footer may SHRINK (`min-w-0`) and may BREAK
(`break-words`), while buttons keep `shrink-0` so case 1 cannot come back.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

_LIVE = Path(__file__).resolve().parents[3] / "web" / "src" / "components" / "live"


def _read(name: str) -> str:
    p = _LIVE / name
    if not p.exists():  # SPA not present in this checkout
        pytest.skip(f"{name} not in this tree")
    return p.read_text()


def _footer_classes() -> str:
    src = _read("CardChrome.tsx")
    body = src[src.index("export function CardFooter"):]
    return " ".join(re.findall(r"'([^']*)'", body[:body.index("</footer>")]))


def test_the_footer_lets_text_shrink_and_break():
    cls = _footer_classes()
    assert "min-w-0" in cls, (
        "CardFooter children must be allowed to shrink; without min-w-0 a long "
        "unbreakable token sets the footer's floor width and justify-end spills "
        "the overflow off the LEFT edge, out of the card")
    assert "break-words" in cls, (
        "CardFooter must give a token with no space in it a break opportunity "
        "(overflow-wrap inherits) — pytest node ids have none")


def test_the_footer_still_protects_its_buttons():
    """Case 1 must not come back while fixing case 3."""
    cls = _footer_classes()
    assert "[&>button]:shrink-0" in cls
    assert "[&>button]:whitespace-nowrap" in cls
    # ...and the shrink/nowrap rules stay scoped to buttons (case 2).
    assert "[&>*]:shrink-0" not in cls
    assert "[&>*]:whitespace-nowrap" not in cls


def test_the_refusal_detail_can_wrap_a_pytest_node_id():
    """The refusal text is the one message a reader most needs in full."""
    src = _read("DraftCard.tsx")
    i = src.index("The gate refused this branch.")
    span = src.rfind("<span className=", 0, i)
    cls = re.search(r'className="([^"]+)"', src[span:i]).group(1)
    assert "min-w-0" in cls and "break-words" in cls, (
        f"refusal detail span must shrink and break, got: {cls!r}")
