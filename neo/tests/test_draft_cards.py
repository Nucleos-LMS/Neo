"""Tests for parse_draft_cards (neo/core/claude_tools.py).

Neo emits a `[DRAFT_CARD: {meta}]` marker when it creates a draft, so the
web UI can render an inline approvable card instead of prose. parse_draft_cards
pulls those markers out, returns the draft-meta dicts, and strips the markers
from the user-visible reply. These tests pin that contract.
"""
import json
import sys
from pathlib import Path


from neo.core.claude_tools import parse_draft_cards  # noqa: E402


def test_extracts_email_draft_and_strips_marker():
    reply = (
        "Drafted a reply to Parker about the PO.\n"
        '[DRAFT_CARD: {"type":"email","to":"parker@example.org","subject":"Re: PO",'
        '"body":"Hi Parker,\\n\\nHere it is.\\n\\nBest,\\nOwner","draft_id":"r123"}]'
    )
    clean, drafts = parse_draft_cards(reply)
    assert len(drafts) == 1
    d = drafts[0]
    assert d["type"] == "email"
    assert d["to"] == "parker@example.org"
    assert d["subject"] == "Re: PO"
    assert d["draft_id"] == "r123"
    assert "Hi Parker," in d["body"]
    # marker stripped, prose summary kept
    assert "DRAFT_CARD" not in clean
    assert "Drafted a reply to Parker about the PO." in clean


def test_multiple_drafts_in_order():
    reply = (
        '[DRAFT_CARD: {"type":"email","to":"a@x.com","draft_id":"id1"}] '
        'and '
        '[DRAFT_CARD: {"type":"slack","channel":"C1","body":"hi","draft_id":"id2"}]'
    )
    clean, drafts = parse_draft_cards(reply)
    assert [d["draft_id"] for d in drafts] == ["id1", "id2"]
    assert "DRAFT_CARD" not in clean


def test_malformed_json_is_left_in():
    reply = 'Here: [DRAFT_CARD: {not valid json}] done'
    clean, drafts = parse_draft_cards(reply)
    assert drafts == []
    # left in so it's visible/debuggable
    assert "[DRAFT_CARD:" in clean


def test_missing_draft_id_is_skipped():
    # No draft_id → the Send button would have nothing to dispatch, so it is
    # NOT treated as a card (and the marker stays visible).
    reply = '[DRAFT_CARD: {"type":"email","to":"a@x.com","subject":"hi"}]'
    clean, drafts = parse_draft_cards(reply)
    assert drafts == []
    assert "[DRAFT_CARD:" in clean


def test_empty_draft_id_is_skipped():
    reply = '[DRAFT_CARD: {"type":"email","draft_id":"   "}]'
    clean, drafts = parse_draft_cards(reply)
    assert drafts == []


def test_no_marker_is_unchanged():
    reply = "Just a normal reply with no draft."
    clean, drafts = parse_draft_cards(reply)
    assert drafts == []
    assert clean == reply


def test_non_object_payload_skipped():
    reply = '[DRAFT_CARD: ["not","an","object"]]'
    clean, drafts = parse_draft_cards(reply)
    assert drafts == []


def test_empty_text():
    assert parse_draft_cards("") == ("", [])


def test_meta_roundtrips_as_json_for_storage():
    # The bot stores json.dumps(meta) as draft_meta_json; ensure the parsed
    # dict is JSON-serializable (no surprise types).
    reply = '[DRAFT_CARD: {"type":"calendar","title":"Sync","attendees":["a@x.com"],"date":"2026-07-01","time":"10:00","draft_id":"ev1"}]'
    _clean, drafts = parse_draft_cards(reply)
    assert len(drafts) == 1
    # must not raise
    encoded = json.dumps(drafts[0])
    assert json.loads(encoded)["draft_id"] == "ev1"


# ---------------------------------------------------------------- progress

def test_progress_card_survives_the_parser_with_a_feed_pointer():
    """A progress card carries a POINTER to a live feed, not numbers.

    A long job shows an interactive status bar as a card in its own
    thread. The meta must round-trip `file`/`poll_secs` untouched — the card
    re-fetches the feed, so anything copied into the marker is stale on
    arrival.
    """
    reply = (
        "Kicked off the import.\n"
        '[DRAFT_CARD: {"type":"progress","title":"Data import",'
        '"file":"review_status.json","poll_secs":10,'
        '"draft_id":"progress-review"}]'
    )
    clean, drafts = parse_draft_cards(reply)
    assert len(drafts) == 1
    d = drafts[0]
    assert d["type"] == "progress"
    assert d["file"] == "review_status.json"
    assert d["poll_secs"] == 10
    assert "DRAFT_CARD" not in clean


def test_progress_card_type_is_registered_in_the_spa():
    """An UNREGISTERED card type does not fail loudly — it renders as an
    EMAIL draft, because DraftCard's dispatch ends in a bare `return
    <EmailDraftCard …>`. So a typo in the registration would put a Send
    button on a status bar instead of erroring. Pin the wiring.
    """
    live = Path(__file__).resolve().parents[2] / "web/src/components/live"
    dispatch = (live / "DraftCard.tsx").read_text()
    assert "ProgressCard" in dispatch, "progress card not imported in DraftCard"
    assert "type === 'progress'" in dispatch, "progress type not dispatched"
    assert (live / "ProgressCard.tsx").exists()


def test_the_model_is_told_how_to_emit_a_progress_card():
    """A card nothing knows how to emit is dead code. The carved progress
    policy (read on demand via the card-policy index) must carry the marker
    shape AND the feed contract."""
    sp = (Path(__file__).resolve().parents[2]
          / "neo" / "core" / "cards" / "progress.md").read_text()
    assert '"type":"progress"' in sp
    assert "stages" in sp and "updated" in sp


def test_otp_card_derives_draft_id_from_vault_id():
    reply = 'Here is the code.\n[DRAFT_CARD: {"type":"otp","vault_id":69}]'
    clean, drafts = parse_draft_cards(reply)
    assert len(drafts) == 1
    assert drafts[0]["vault_id"] == "69"
    assert drafts[0]["draft_id"] == "otp-69"
    assert "DRAFT_CARD" not in clean


def test_otp_card_never_persists_a_value():
    reply = '[DRAFT_CARD: {"type":"otp","vault_id":"69","code":"123456","seed":"JBSWY3DP"}]'
    _clean, drafts = parse_draft_cards(reply)
    assert "code" not in drafts[0] and "seed" not in drafts[0]


def test_otp_card_without_usable_id_leaves_marker():
    reply = '[DRAFT_CARD: {"type":"otp","vault_id":"azure"}]'
    clean, drafts = parse_draft_cards(reply)
    assert drafts == []
    assert "DRAFT_CARD" in clean
