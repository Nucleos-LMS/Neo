"""F3: the DRAFT_CARD policy is an always-loaded INDEX plus
per-type detail files read on demand.

The full per-type card policies used to sit inline in MCP_TOOL_ACCESS —
~6.7k tokens, 27.6% of Neo's controllable context, paid on every turn
including the majority that never emit a card. Now the prompt carries a
compact index (plus the invariants a model must know BEFORE acting:
draft-first, card-never-prose, the Cc rule), and the marker schemas live in
neo/core/cards/<name>.md behind the same read-before-use contract as the
SKILL INDEX.

These tests pin the seam so a future edit can't quietly break it:
  - the sentinels never reach the model;
  - index and files stay in lockstep (a file without an index line is
    invisible; an index line without a file is a 'cat' that errors mid-turn);
  - the load-bearing invariants stayed in the always-loaded text;
  - the carve actually bought the tokens back.
"""
from __future__ import annotations

import sys
from pathlib import Path


from neo.core import shared_prompts as SP  # noqa: E402

CARDS_DIR = Path(SP.__file__).resolve().parent / "cards"


def test_no_sentinel_reaches_any_rendered_prompt():
    for text in (SP.MCP_TOOL_ACCESS, SP.MCP_TOOL_ACCESS_TEMPLATE,
                 SP.SLACK_PROMPT):
        assert "<<CARD_POLICY>>" not in text
    # The template legitimately still holds the cc sentinel; the rendered
    # prompts must not.
    for text in (SP.MCP_TOOL_ACCESS, SP.SLACK_PROMPT):
        assert "<<ECHO_CC_RULE>>" not in text


def test_index_is_in_the_always_loaded_prompt():
    assert "APPROVAL CARDS — INDEX" in SP.MCP_TOOL_ACCESS
    from neo.core import paths
    assert f"cat {paths.home()}/neo/core/cards/" in SP.MCP_TOOL_ACCESS


def test_index_carries_the_cc_rule_slot():
    # The per-user Cc-echo substitution rides inside the index now; if the
    # sentinel leaves CARD_POLICY_INDEX, mcp_tool_access(user) silently stops
    # personalizing and every user gets the default.
    assert "<<ECHO_CC_RULE>>" in SP.CARD_POLICY_INDEX
    assert "DO NOT CC NEO" in SP.MCP_TOOL_ACCESS  # default rendering


def test_index_and_files_in_lockstep():
    on_disk = set(SP.card_policy_names())
    assert on_disk, "no card policy files found next to shared_prompts.py"
    for name in on_disk:
        assert f"{name}.md" in SP.CARD_POLICY_INDEX, (
            f"cards/{name}.md exists but the index never mentions it — "
            "the model can't discover it"
        )
    # Every <name>.md the index names must exist (a dangling line is a cat
    # that errors in the middle of a live turn).
    import re
    for name in re.findall(r"(\w[\w-]*)\.md", SP.CARD_POLICY_INDEX):
        assert name in on_disk, f"index names cards/{name}.md but it is not on disk"


def test_expected_card_types_have_files():
    expected = {
        "email", "slack", "teams", "imessage", "calendar", "buffer",
        "youtube", "cart", "thread", "app", "progress", "selfmod",
        "connect", "secret", "apps",
    }
    assert expected <= set(SP.card_policy_names())


def test_card_policy_loader_returns_real_detail():
    email = SP.card_policy("email")
    assert "EMAIL SEND POLICY" in email          # the never-auto-send rule
    assert "DRAFT_CARD" in email
    assert "schedule" in email                   # rule 5 rides in email.md
    assert "SLACK OUTBOUND POLICY" in SP.card_policy("slack")
    assert "SECRET_CARD" in SP.card_policy("secret")
    assert "CONNECT_CARD" in SP.card_policy("connect")


def test_loader_rejects_path_tricks():
    import pytest
    with pytest.raises(FileNotFoundError):
        SP.card_policy("../shared_prompts")


def test_always_loaded_invariants_survived_the_carve():
    body = SP.MCP_TOOL_ACCESS
    # Draft-first: the human taps Send, Neo never transmits.
    assert "NEVER call any tool that transmits email" in body
    assert "2+ people" in body
    # Card-never-prose, marker mechanics.
    assert "never pasted prose" in body
    assert "OWN line" in body
    # Read-before-emit contract.
    assert "BEFORE EMITTING ANY CARD TYPE" in body


def test_connect_card_index_line_routes_signin_intent():
    """Regression: 'connect me to the portal' never surfaced CONNECT_CARD because
    nothing in the always-loaded index mapped sign-in/connect/control-the-
    browser phrasing to it — the model fell through to a watch-only browser
    card or a hand-rolled script instead. The index line (read on every
    turn, not just turns that already know to open connect.md) must name
    the trigger."""
    # Normalize whitespace: the index hard-wraps lines for readability, which
    # must not change what substring checks (or a model reading it) see.
    flat = " ".join(SP.CARD_POLICY_INDEX.split())
    assert "sign in to X" in flat
    assert "connect X" in flat
    assert "control the browser" in flat
    assert "watch-only browser card" in flat


def test_connect_detail_covers_unknown_browser_session_platforms():
    """The detail file must not just gesture at 'see ADDING A NEW APP below'
    with no such section (a dangling reference a turn actually hit) —
    it must say what to do: register in the SAME turn, then this same card,
    and explicitly rule out the watch-only browser card and a hand-rolled
    sign-in script as substitutes."""
    body = SP.card_policy("connect")
    flat = " ".join(body.split())
    assert "SAME turn" in flat
    assert "apps.md" in flat
    assert "browser_session" in flat
    assert "hand-roll" in flat
    # No more dangling forward-reference to a section that doesn't exist.
    assert "see ADDING A NEW APP below" not in flat


def test_the_carve_actually_bought_the_tokens_back():
    # The index (always loaded) must stay an order of magnitude smaller than
    # the detail it replaced; if someone starts growing the index back toward
    # the old inline policy, this is the tripwire.
    detail = sum(len(SP.card_policy(n)) for n in SP.card_policy_names())
    assert detail > 20_000, "detail files look truncated"
    assert len(SP.CARD_POLICY_INDEX) < 4_000, (
        "CARD_POLICY_INDEX is growing back into an inline policy — "
        "new card types get ONE index line; detail goes in cards/<name>.md"
    )
