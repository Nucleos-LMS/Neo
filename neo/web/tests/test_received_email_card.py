"""A card that SHOWS an existing email is the documented shape
{"type":"email","sent":true,"message_id":"<id>"} (neo/core/cards/email.md
rule 1). It carries no draft_id, and parse_draft_cards used to drop it for
that reason, leaving the raw marker in the reply."""
from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from neo.core.claude_tools import parse_draft_cards  # noqa: E402

MID = "AAMkADIx-ExampleFolderId00000AACTscN8AAA="


def test_documented_received_email_marker_renders():
    text = ('Both replies are below.\n\n'
            f'[DRAFT_CARD: {{"type":"email","sent":true,"message_id":"{MID}"}}]\n'
            f'[DRAFT_CARD: {{"type":"email","sent":true,"message_id":"{MID}x"}}]')
    clean, cards = parse_draft_cards(text)
    assert [c["draft_id"] for c in cards] == [MID, MID + "x"]
    assert "DRAFT_CARD" not in clean


def test_unsent_card_without_draft_id_still_refused():
    # Only a SHOWN message may borrow its message id: an unsent card with no
    # draft id has nothing for Send to dispatch and must stay visible.
    text = f'[DRAFT_CARD: {{"type":"email","message_id":"{MID}"}}]'
    clean, cards = parse_draft_cards(text)
    assert cards == []
    assert "DRAFT_CARD" in clean


def test_explicit_draft_id_wins():
    text = f'[DRAFT_CARD: {{"type":"email","sent":true,"message_id":"{MID}","draft_id":"d1"}}]'
    _, cards = parse_draft_cards(text)
    assert cards[0]["draft_id"] == "d1"
