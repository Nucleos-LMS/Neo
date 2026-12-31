"""Tests for the shared sensitivity gate (gate.evaluate).

Pins the byte-identical behavior that bot.py + teams.py both encode, so the
extraction can't silently change how a non-owner's reply is screened.
"""
from __future__ import annotations

import sys
from pathlib import Path
from neo.core.gate import GateOutcome, evaluate  # noqa: E402


def _classify(verdict):
    def c(request_text, reply, *, requester_is_owner=False):
        return verdict
    return c


def _redact(s):
    return s.replace("SECRET", "[redacted]")


def test_owner_bypasses_gate():
    out = evaluate(request_text="anything", reply="the reply",
                   requester_is_owner=True, classify=_classify("block"))
    assert out.action == "post"
    assert out.reply == "the reply"  # never classified


def test_disabled_bypasses_gate():
    out = evaluate(request_text="x", reply="r", requester_is_owner=False,
                   enabled=False, classify=_classify("block"))
    assert out.action == "post"
    assert out.reply == "r"


def test_block_verdict():
    out = evaluate(request_text="x", reply="r", requester_is_owner=False,
                   classify=_classify("block"))
    assert out.action == "block"
    assert out.reply is None


def test_ask_owner_holds_with_unredacted_reply():
    out = evaluate(request_text="x", reply="hold me", requester_is_owner=False,
                   classify=_classify("ask_owner"))
    assert out.action == "hold"
    assert out.reply == "hold me"


def test_share_redacts_and_posts():
    out = evaluate(request_text="x", reply="has a SECRET in it",
                   requester_is_owner=False,
                   classify=_classify("share"), redact=_redact)
    assert out.action == "post"
    assert out.reply == "has a [redacted] in it"


def test_classify_error_fails_safe_to_hold():
    def boom(*a, **k):
        raise RuntimeError("classifier down")
    out = evaluate(request_text="x", reply="r", requester_is_owner=False,
                   classify=boom)
    assert out.action == "hold"  # fail safe to ask_owner, never post or crash
    assert isinstance(out, GateOutcome)
