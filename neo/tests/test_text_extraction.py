"""Regression tests for Slack event text extraction.

Example: a user at-mentions Neo
in a channel with a Blair thread shared as an attachment. The top-level
event.text was empty, the content was in event.attachments[].message_blocks.
Bot replied "(empty message — send some text and I'll work on it)".

Fix: _extract_text_from_event walks attachments and blocks with substring
dedupe (because normal DMs put the same content in event.text AND in a
rich_text block, and naive concatenation would double everything).
"""
from __future__ import annotations

import sys
from pathlib import Path


from neo.channels.slack.bot import _extract_text_from_event  # noqa: E402


def test_normal_dm_text_returns_directly():
    event = {"text": "hey what's up"}
    assert _extract_text_from_event(event) == "hey what's up"


def test_normal_dm_with_block_dupe_does_not_double():
    """Slack delivers normal DMs with identical text in event.text AND in
    a rich_text block. Without dedupe we'd get "hey\\nhey"."""
    event = {
        "text": "hey what's up",
        "blocks": [
            {"type": "rich_text", "elements": [
                {"type": "rich_text_section", "elements": [
                    {"type": "text", "text": "hey what's up"}
                ]}
            ]}
        ],
    }
    out = _extract_text_from_event(event)
    assert out.count("hey what's up") == 1


def test_shared_message_attachment_replicates_finley_thread():
    """Replicates the Blair shared-thread case: text empty, content in
    attachments[].message_blocks[].message.blocks."""
    event = {
        "text": "",
        "attachments": [{
            "author_name": "Blair Smith",
            "fallback": "Project next steps from Blair",
            "message_blocks": [{
                "message": {
                    "blocks": [
                        {"type": "rich_text", "elements": [
                            {"type": "rich_text_section", "elements": [
                                {"type": "text", "text": "Confirming Tuesday 3pm works"}
                            ]}
                        ]}
                    ]
                }
            }]
        }],
    }
    out = _extract_text_from_event(event)
    assert "Confirming Tuesday 3pm works" in out
    assert "Blair Smith" in out  # author_name surfaced for context


def test_attachment_title_and_text_both_surface():
    event = {
        "text": "",
        "attachments": [{
            "title": "Quote attached",
            "text": "amount: $100",
        }],
    }
    out = _extract_text_from_event(event)
    assert "Quote attached" in out
    assert "$100" in out


def test_empty_event_returns_empty_string():
    """Pure no-content event must not raise — _process handles empty."""
    assert _extract_text_from_event({}) == ""
    assert _extract_text_from_event({"text": "  "}) == ""
