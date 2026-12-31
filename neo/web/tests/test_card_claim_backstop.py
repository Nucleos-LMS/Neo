"""A reply that says "here's the card" must have a card under it.

A turn can announce a draft card in prose ("Here's the card.") and emit no
[DRAFT_CARD] marker. Nothing renders, and the person has no Send button. A model
can even name that mistake in a message and repeat it a paragraph later.
The shared delivery pipeline (_deliver_neo_reply) now checks: zero cards
parsed AND prose that announces one → append an honest correction and log a
WARNING. Prose is not evidence of what was emitted; the parse result is.

These tests exercise the phrase matcher directly. The full pipeline is covered
by the route tests; the matcher is where the judgement lives.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.web.routes.tasks import _claims_a_card  # noqa: E402


@pytest.mark.parametrize("text", [
    "Everything intact. Here's the card.",
    "Here’s the card.",                                  # curly apostrophe
    "Here's your draft card for review.",
    "The card's there now, with the PNGs on it.",
    "The card is ready above.",
    "Card is now below — hit Send when you're happy.",
    "I've emitted the card with the real draft id.",
    "Created the card; tap the Send button to go.",
])
def test_announcements_of_a_card_are_detected(text):
    assert _claims_a_card(text), text


@pytest.mark.parametrize("text", [
    # Talking ABOUT cards while explaining is not announcing one.
    "The card was missing because I never emitted the marker.",
    "Cards render from [DRAFT_CARD] markers; prose has no Send button.",
    "I'll check whether the card path dispatches the real draft.",
    "The team asked for PNGs, not a business card.",
    "",
    "Jordan,\n\nThanks for sending this over.\n\nBest,\n\nAlex",
])
def test_discussion_of_cards_is_not_flagged(text):
    assert not _claims_a_card(text), text


def test_the_pipeline_applies_it_only_when_no_card_was_parsed():
    """Pin the wiring: the check must run against the PARSE RESULT, after
    parse_draft_cards/parse_connect_cards, and only append when both lists are
    empty. A reply that really did emit a card must not be second-guessed."""
    src = (Path(__file__).resolve().parents[3] / "neo" / "web" / "routes" / "tasks.py").read_text()
    body = src[src.index("def _deliver_neo_reply("):]
    parse_at = body.index("parse_draft_cards(final_text)")
    # Every parsed card kind counts (audit: secret cards were missed).
    any_at = body.index("_emitted_any_card = bool(draft_cards or connect_cards or secret_cards)")
    check_at = body.index("if (not _emitted_any_card and _claims_a_card(clean_text)")
    assert parse_at < any_at < check_at
    assert parse_at < check_at, "the claim check must come AFTER the card parse"
    assert "didn't actually create one" in body
    assert 'log.warning(\n            "reply claims a card but emitted none' in body


def test_every_delivery_now_logs_its_card_counts():
    """Observability: one missing card needed a dozen queries because delivery logged
    nothing on success. One INFO line per delivery, with counts."""
    src = (Path(__file__).resolve().parents[3] / "neo" / "web" / "routes" / "tasks.py").read_text()
    assert '"deliver task=%s chars=%d draft_cards=%d connect_cards=%d partials=%s"' in src
