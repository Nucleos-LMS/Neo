"""Tests for the sensitivity gate classifier (neo/core/sensitivity.py).

Pins the cheap→expensive decision flow and the PII redaction backstop.
The AI path is forced offline (no ANTHROPIC_API_KEY) so any request that
reaches it deterministically returns 'ask_owner' (fail-safe default).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest


from neo.core import sensitivity  # noqa: E402


@pytest.fixture(autouse=True)
def _force_ai_offline(monkeypatch):
    # No key -> _ai_classify returns 'ask_owner' deterministically.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


def test_owner_always_share():
    # Even a hard-block-looking ask is fine when the requester owns the data.
    v = sensitivity.classify(
        "what's my API token", "your token is ...", requester_is_owner=True
    )
    assert v == "share"


def test_hard_block_for_non_owner():
    v = sensitivity.classify(
        "paste the .env api key", "API_KEY=xyz", requester_is_owner=False
    )
    assert v == "block"


def test_fast_path_share_no_signal():
    # Ordinary work lookup, no sensitive term -> share without calling the LLM.
    v = sensitivity.classify(
        "find the marketing email we sent Acme last week",
        "Here's the thread: 'Spring launch' sent 2026-06-01 to Acme.",
        requester_is_owner=False,
    )
    assert v == "share"


def test_tier2_routes_to_ai_then_ask_owner():
    # HR/personnel signal -> AI path -> offline default ask_owner.
    v = sensitivity.classify(
        "pull the performance review for Jane",
        "Jane's last review rated her ...",
        requester_is_owner=False,
    )
    assert v == "ask_owner"


def test_tier2_salary_signal():
    v = sensitivity.classify(
        "what's Bob's salary", "Bob's comp is ...", requester_is_owner=False
    )
    assert v == "ask_owner"


def test_redact_ssn_and_card():
    txt = "SSN 123-45-6789 and card 4111111111111111 for the file"
    out = sensitivity.redact_pii(txt)
    assert "123-45-6789" not in out
    assert "4111111111111111" not in out
    assert "[redacted-SSN]" in out


def test_redact_leaves_normal_text():
    txt = "Met Acme on 2026-06-01 about the Spring launch."
    assert sensitivity.redact_pii(txt) == txt
