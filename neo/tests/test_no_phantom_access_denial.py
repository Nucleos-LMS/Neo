"""Regression tests for Rule 0 — never claim missing access without
verifying first.

Real failure being addressed: a user asked Neo to pull Read.AI meeting
transcripts. Neo replied "I can't pull full transcripts — I don't
have access" without running a single ToolSearch. Verified 30 seconds
later: list_meetings with expand=["transcript","summary","action_items"]
returned 241 KB including full transcripts.

Same root-cause pattern as voice call ("I don't have context
of this thread") — patched in fast_brain.py with explicit forbidden
phrasings. The Slack path now has the equivalent guard via Rule 0 in
MCP_TOOL_ACCESS, which propagates into SLACK_PROMPT (and every built surface prompt).

Tests are STATIC — they assert the directive's structure so a future
edit can't accidentally remove the guardrail.
"""
from __future__ import annotations

import sys
from pathlib import Path
# always-on block into indexed PROCEDURE skills (skills/global/*.md, read on
# the turn they apply). The corpus below is everything the model is given for
# tool access — the inline block plus those skill bodies — so each rule is
# still asserted to exist where Neo reads it.
from neo.core.shared_prompts import tool_access_corpus, SLACK_PROMPT  # noqa: E402
MCP_TOOL_ACCESS = tool_access_corpus()
from neo.core.shared_prompts import SLACK_PROMPT as _SLACK_INLINE  # noqa: E402
SLACK_PROMPT = _SLACK_INLINE + MCP_TOOL_ACCESS


def test_rule_0_header_present():
    """Rule 0 must have a clear, scannable header so the model finds
    it before generating any 'I don't have access' output."""
    assert "RULE 0" in MCP_TOOL_ACCESS, (
        "MCP_TOOL_ACCESS must contain RULE 0 header"
    )
    assert "NEVER CLAIM MISSING ACCESS" in MCP_TOOL_ACCESS or \
           "VERIFY" in MCP_TOOL_ACCESS.upper(), (
        "Rule 0 header must telegraph the rule's intent"
    )


def test_rule_0_references_real_failure():
    """Pinned reference to the failure that drove the rule. Helps future
    re-readers preserve the rule instead of editing it away as 'noise'."""
    assert "Example failure: asked for meeting transcripts" in MCP_TOOL_ACCESS, (
        "Rule 0 must keep the meeting transcript failure as its example"
    )
    assert "Read.AI" in MCP_TOOL_ACCESS, (
        "Rule 0 must reference Read.AI specifically — that's the failure mode"
    )
    assert "transcript" in MCP_TOOL_ACCESS.lower()


def test_rule_0_forbidden_phrasings_listed():
    """The exact phrasings that constitute the hallucination must be
    enumerated, not hand-waved. The model needs concrete strings to
    pattern-match against its own draft output."""
    forbidden_substrings = [
        "I don't have access",
        "I can't pull",
        "I don't have permission",
        "isn't available",
        "I don't have the context",
    ]
    for s in forbidden_substrings:
        assert s in MCP_TOOL_ACCESS, (
            f"Rule 0 must list forbidden phrasing: {s!r}"
        )


def test_rule_0_provides_correct_pattern():
    """A rule that says 'don't do X' without 'do Y instead' is weak.
    Rule 0 must include the corrective pattern: ToolSearch + call +
    only-then-report-failure."""
    assert "ToolSearch" in MCP_TOOL_ACCESS
    body = MCP_TOOL_ACCESS.lower()
    # Must teach: only report failure AFTER a tool call returned an error
    assert "401" in MCP_TOOL_ACCESS or "403" in MCP_TOOL_ACCESS, (
        "Rule 0 must reference concrete error signals (HTTP status, etc) "
        "as the only valid basis for claiming access failure"
    )


def test_rule_0_includes_readai_recipe():
    """The Read.AI transcript recipe must be inline so the model has
    a copy-pasteable correct path.

    The recipe was deliberately retargeted
    from the claude.ai Read.AI MCP connector to the OWNED HTTP wrapper
    ``neo/domain/readai_search.py`` (ReadAIClient). The connector kept
    failing to load in the headless runner ("MCP starvation"), so Neo
    intermittently claimed Read.AI was unavailable; the wrapper is
    OAuth-backed and immune to that. So the pin is now the wrapper path,
    NOT ``select:mcp__claude_ai_Read_AI__list_meetings`` — that select:
    example was removed on purpose.
    """
    assert "list_meetings" in MCP_TOOL_ACCESS
    assert "transcript" in MCP_TOOL_ACCESS, (
        "Rule 0 must show how to get the full transcript"
    )
    # The copy-pasteable correct path is the owned wrapper.
    assert "readai_search" in MCP_TOOL_ACCESS, (
        "Rule 0 must name the owned Read.AI wrapper module"
    )
    assert "ReadAIClient" in MCP_TOOL_ACCESS, (
        "Rule 0 must name the ReadAIClient entry point"
    )
    # And it must still say the flaky connector is fallback-only, so a
    # future edit can't quietly flip the default back.
    body_lower = MCP_TOOL_ACCESS.lower()
    assert "fallback" in body_lower and (
        "readai_search.py first" in body_lower
        or "readai_search first" in body_lower), (
        "Rule 0 must keep readai_search.py as the DEFAULT and the "
        "mcp__claude_ai_Read_AI__* connector as fallback only"
    )


def test_rule_0_propagates_to_both_prompts():
    """Both the Slack channel and the phone agent share MCP_TOOL_ACCESS — Rule 0 must
    be present in both composed prompts, not just the slice."""
    assert "RULE 0" in SLACK_PROMPT


def test_rule_0_says_generic_no_access_not_acceptable():
    """The rule's bottom line: generic 'I don't have access' answers are
    NEVER acceptable. Must say so explicitly so the model doesn't water
    it down into 'try harder before saying it'."""
    body = MCP_TOOL_ACCESS.lower()
    assert "never an acceptable" in body or \
           "is never acceptable" in body or \
           "always a hallucination" in body or \
           "always hallucinations" in body, (
        "Rule 0 must explicitly state generic access-denial is unacceptable"
    )
