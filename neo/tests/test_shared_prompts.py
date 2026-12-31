"""Snapshot-style tests for shared_prompts.build_slack_prompt.

When someone forwards a colleague's request via the Send-to-Neo shortcut,
the first reply must not hedge ("That message doesn't read like it's from
you... What would you like me to do?"). It should propose concrete actions
("Jordan asked X — want me to draft a reply / file it / pull the doc?").

The fix is two-part: (1) the shortcut handler now passes a resolved
``forwarded_from`` name, and (2) shared_prompts.build_slack_prompt
weaves both a generic FORWARDED_MESSAGE_RULES block AND the resolved
name into the system prompt so Claude defaults to action-mode.

This file pins both halves so regressions surface immediately.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path


from neo.core.shared_prompts import (  # noqa: E402
    FORWARDED_MESSAGE_RULES,
    SLACK_PROMPT,
    build_slack_prompt,
)

# Per-service recipes moved from the always-on block into indexed
# PROCEDURE skills; the corpus is the inline block plus those bodies — what a
# turn that touches the service actually reads.
from neo.core.shared_prompts import tool_access_corpus as _tool_access_corpus  # noqa: E402
MCP_TOOL_ACCESS = _tool_access_corpus()
from neo.core.shared_prompts import SLACK_PROMPT as _SLACK_INLINE  # noqa: E402
SLACK_PROMPT = _SLACK_INLINE + MCP_TOOL_ACCESS


def test_slack_prompt_includes_forwarded_message_rules():
    """The "this is forwarded, default to action-mode" teaching must
    ship with every Slack prompt, regardless of context — even on a
    fresh DM that didn't originate from the shortcut, Claude shouldn't
    have to re-learn the format mid-turn."""
    assert FORWARDED_MESSAGE_RULES in SLACK_PROMPT


def test_build_slack_prompt_without_forwarded_from_matches_base(monkeypatch):
    """No context hint → returned prompt is exactly the composed base.
    Guards against accidentally appending an empty hint line.

    Unified response engine: build_slack_prompt
    stopped being ``SLACK_PROMPT + optional hint`` and became
    ``build_core_prompt(surface="slack") + FORWARDED_MESSAGE_RULES +
    SLACK_OUTPUT_POLICY``. The legacy SLACK_PROMPT constant is now a strict
    SUBSET (no live-time header, no confirm/prior-work/skills sections), so
    equality against it is no longer the contract. What this test protects —
    "a blank/whitespace forwarded_from must add NOTHING" — is unchanged, so
    it is pinned against the real composed base instead.

    current_time_block() stamps a live minute-resolution timestamp, so it is
    frozen here; otherwise these four calls could straddle a minute boundary
    and flake.
    """
    from neo.core import shared_prompts

    monkeypatch.setattr(
        shared_prompts, "current_time_block", lambda *a, **k: "=== TIME (frozen) ===\n"
    )

    base = shared_prompts.build_slack_prompt()

    # Pin the actual composition, so a silently-dropped section fails here.
    assert base == (
        shared_prompts.build_core_prompt(surface="slack", user=None)
        + shared_prompts.FORWARDED_MESSAGE_RULES
        + shared_prompts.SLACK_OUTPUT_POLICY
    )

    # The real guard: no hint line for an absent/blank/whitespace sender.
    assert shared_prompts.build_slack_prompt(forwarded_from=None) == base
    assert shared_prompts.build_slack_prompt(forwarded_from="") == base
    assert shared_prompts.build_slack_prompt(forwarded_from="   ") == base

    # And the other direction: a REAL name appends exactly the hint line and
    # nothing else. Together with the four equalities above this proves the
    # blank cases append nothing at all (the "dangling empty hint" bug).
    assert shared_prompts.build_slack_prompt(forwarded_from="Drew Example") == (
        base + "\nForwarded sender (resolved): Drew Example\n"
    )

    # The legacy constant must still be carried inside the composed prompt's
    # core teaching, even though it is no longer byte-equal.
    assert shared_prompts.SECURITY_POLICY in base
    assert shared_prompts.MCP_TOOL_ACCESS in base
    assert shared_prompts.PRE_PROVISIONED_IDENTITIES in base


def test_build_slack_prompt_pins_resolved_sender():
    """With `forwarded_from="Drew Example"`, the assembled prompt must
    include (a) the FORWARDED_MESSAGE_RULES so Claude knows the
    semantics, AND (b) the structured "Forwarded sender (resolved):
    Drew Example" line so the model uses the name directly without
    re-deriving from the prefix."""
    prompt = build_slack_prompt(forwarded_from="Drew Example")
    # Base teaching block still present.
    assert FORWARDED_MESSAGE_RULES in prompt
    # Structured hint added at the tail.
    assert "Forwarded sender (resolved): Drew Example" in prompt


def test_build_slack_prompt_forwarded_section_action_mode_keywords():
    """The forwarded-message block must explicitly tell Claude to
    default to action-suggestion mode (the actual behavior change
    Alex wants), not clarification-mode."""
    # These exact phrases from the ticket spec ensure the rule fires.
    needles = [
        "FORWARDED MESSAGES",
        "action-suggestion mode",
        "draft a reply",
    ]
    for needle in needles:
        assert needle in FORWARDED_MESSAGE_RULES, (
            f"FORWARDED_MESSAGE_RULES lost keyword: {needle!r}"
        )
    # ...and that the forwarded text is not the requester's own words
    # (whoever the deployment's requester is).
    assert re.search(r"NOT [\w' ]+ own words", FORWARDED_MESSAGE_RULES), (
        "FORWARDED_MESSAGE_RULES lost the 'NOT ... own words' rule")


def test_build_slack_prompt_tells_claude_not_to_echo_user():
    """Ticket's #2 rule: 'Do NOT echo "you said X" — say "<sender> said
    X".' Pin so a future "let's be terser" edit doesn't drop it."""
    assert "<sender>" in FORWARDED_MESSAGE_RULES
    assert "you said" in FORWARDED_MESSAGE_RULES.lower() or \
           "as if Alex typed it" in FORWARDED_MESSAGE_RULES


def test_slack_prompt_teaches_clickup_notion_python_fallback():
    """Ticket clickup-notion-connectors: when the
    claude.ai ClickUp/Notion MCP connectors aren't reachable from the
    subprocess, Neo must know to call the Python wrappers via Bash
    instead of returning a generic "I don't have access". Pin both
    wrapper module names so a copy-paste mistake renaming one of them
    fails this test instead of silently breaking the prompt."""
    needles = [
        "neo/domain/clickup.py",
        "neo/domain/notion.py",
        "clickup_enabled.flag",
        "notion_enabled.flag",
        "from neo.domain.clickup import",
        "from neo.domain.notion import",
    ]
    for needle in needles:
        assert needle in SLACK_PROMPT, (
            f"SLACK_PROMPT lost fallback teaching: {needle!r}"
        )


def test_slack_prompt_teaches_ms_graph_mirror_recipe():
    """Ticket ms-graph-integration: Neo must know how
    to reach Microsoft 365 (SharePoint/OneDrive/Outlook/Teams) via the
    flag-gated Python wrapper, and must default to dry-run before any
    mirror operation that would change shared state.

    Pin (a) the wrapper module + flag (never a token path), (b) the
    dry_run-first instruction, and (c) the resolve_user → guest invite
    classification rule, so a future refactor that drops the recipe
    fails this test loudly."""
    needles = [
        "neo/domain/ms_graph.py",
        "ms_graph_enabled.flag",
        "from neo.domain.ms_graph import GraphClient",
        "NotSentYet",       # the service holds the key and asks before a send
        "mirror_drive_folder_to_sharepoint",
        "dry_run=True",
        "DRY-RUN FIRST",
        # Recipient classification (Alex-feedback: see who's getting a
        # guest invite vs a direct grant BEFORE acting).
        "guest_invites",
    ]
    for needle in needles:
        assert needle in SLACK_PROMPT, (
            f"SLACK_PROMPT lost ms-graph teaching: {needle!r}"
        )
