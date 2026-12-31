"""Regression tests for the MCP_TOOL_ACCESS execution rules
(Rule 1 + Rule 2 + select: pattern guidance, shipped).

Real bugs being addressed:

  Bug B (verified live): in subprocess --print mode, the
  model has a strong Bash bias — even when ToolSearch resolves an MCP
  tool's schema, the model often still falls to Bash + OAuth-Python
  for grounded queries. With explicit two-step instruction:
    Step 1: ToolSearch select:<exact_name>
    Step 2: <exact_name>(...)
  the model uses MCPs directly (24s, 2 tool calls) instead of Bash
  (55s, 10 tool calls). Rule 1 in MCP_TOOL_ACCESS is the directive that
  enables this when the model autonomously chooses.

  The 01:07 triage failure: model gave up after 23 ToolSearch attempts
  and posted "MCPs unreachable". Rule 2 explicitly forbids the
  surrender pattern and routes to OAuth-Bash fallback.

  The "single-word ToolSearch returns empty" bug: queries like
  "superhuman" or "clickup" don't index well. Multi-word ("superhuman
  email", "clickup task project") match. The new TASK→TOOL MAPPING
  uses select:<exact_name> primary + multi-word alt.
"""
from __future__ import annotations

import sys
from pathlib import Path
# always-on block into indexed PROCEDURE skills (skills/global/*.md, read on
# the turn they apply). The corpus below is everything the model is given for
# tool access — the inline block plus those skill bodies — so each rule is
# still asserted to exist where Neo reads it.
from neo.core.shared_prompts import tool_access_corpus  # noqa: E402
MCP_TOOL_ACCESS = tool_access_corpus()


def test_rule_1_forbids_bash_fallback_when_toolsearch_resolves():
    """Rule 1 must teach: after ToolSearch returns a match, CALL THE TOOL.
    Don't fall through to Bash."""
    body = MCP_TOOL_ACCESS.lower()
    # The directive must include the imperative
    assert "rule 1" in body, "Rule 1 header must be present"
    # And the actionable verb
    assert "call the tool" in body or "call this tool" in body, (
        "Rule 1 must direct the model to CALL the matched tool"
    )
    # And the explicit anti-Bash directive
    assert "do not fall through to bash" in body or \
           "do not fall to bash" in body or \
           "do not use bash" in body, (
        "Rule 1 must explicitly forbid Bash fallback after ToolSearch resolves"
    )


def test_rule_2_kills_the_surrender_mode():
    """Rule 2 must teach: if ToolSearch returns 0, fall to OAuth-Bash.
    NEVER report 'MCPs unreachable' generically."""
    body = MCP_TOOL_ACCESS.lower()
    assert "rule 2" in body, "Rule 2 header must be present"
    # The forbidden phrasings the model used to emit
    assert "mcps unreachable" in body or "mcp unreachable" in body
    # The required action
    assert "oauth" in body and "fall through" in body, (
        "Rule 2 must route ToolSearch-empty cases to the OAuth fallback"
    )


def test_select_syntax_is_documented_with_examples():
    """The model needs concrete `select:<exact_name>` examples to copy.
    Without these, it tries one-word keyword queries that don't index."""
    # At least 3 select: example tool names should be in the prompt
    select_count = MCP_TOOL_ACCESS.count("select:mcp__claude_ai_")
    assert select_count >= 5, (
        f"expected ≥5 select:mcp__... examples in MCP_TOOL_ACCESS, "
        f"found {select_count}"
    )


def test_select_examples_cover_main_services():
    """Every service Alex uses most must have a concrete, copy-pasteable
    access path in the prompt.

    Several of these deliberately stopped being MCP `select:` examples,
    so they are pinned against their CURRENT owned-wrapper path instead:

      * Calendar — removed. Alex migrated his
        WORK calendar off Google to Outlook / M365, so the
        default read path is ms_graph.GraphClient. Google Calendar
        (gcal_*) survives only as his PERSONAL free/busy calendar.
      * Read.AI — removed. The claude.ai
        connector kept failing to load headless ("MCP starvation"), so
        readai_search.ReadAIClient became the default path.
      * Slack + ClickUp — removed (no-MCP-by-default flip;
        Alex: "we shouldn't even be using any mcp by default"). Slack
        reads go through neo/channels/slack/slack_api.py (bot token); ClickUp goes
        through neo/domain/clickup.py. The surviving select: examples
        (Superhuman, HubSpot, Drive) are last-resort PROBES for
        no-wrapper gaps, not defaults.

    Regressing any of these back to an MCP-first mention is a real bug,
    hence the wrapper assertions rather than a shortened list.
    """
    must_appear = [
        "select:mcp__claude_ai_Superhuman__",
        "select:mcp__claude_ai_HubSpot__",
        "select:mcp__claude_ai_Google_Drive__",
    ]
    for needle in must_appear:
        assert needle in MCP_TOOL_ACCESS, (
            f"MCP_TOOL_ACCESS missing select: example for: {needle}"
        )

    # Calendar: owned MS Graph wrapper is the work-calendar path.
    assert "GraphClient" in MCP_TOOL_ACCESS, (
        "MCP_TOOL_ACCESS must give the work-calendar path via "
        "neo.domain.ms_graph.GraphClient (Outlook/M365)"
    )
    assert "list_calendar_events" in MCP_TOOL_ACCESS, (
        "MCP_TOOL_ACCESS must name the concrete calendar read call"
    )
    # Read.AI: owned HTTP wrapper is the meetings path.
    assert "ReadAIClient" in MCP_TOOL_ACCESS, (
        "MCP_TOOL_ACCESS must give the Read.AI path via "
        "neo.domain.readai_search.ReadAIClient"
    )
    assert "list_meetings" in MCP_TOOL_ACCESS, (
        "MCP_TOOL_ACCESS must name the concrete Read.AI list call"
    )
    # Slack: owned bot-token wrapper is the read path (since the no-MCP flip).
    assert "slack_api" in MCP_TOOL_ACCESS, (
        "MCP_TOOL_ACCESS must route Slack reads via neo/channels/slack/slack_api.py"
    )
    assert "search_messages" in MCP_TOOL_ACCESS, (
        "MCP_TOOL_ACCESS must name the concrete Slack search call"
    )


def test_no_mcp_by_default_flip_2026_10_28():
    """Alex: "we shouldn't even be using any mcp by default".
    Live sessions spawn with mcp_servers=0 (0/400 sampled, see
    neo/core/spawn_options.py), so the prompt must never route a
    wrapper-covered service through a connector first.

    Mutation-style pins — each assertion fails if the old MCP-first text
    sneaks back:
    """
    body = MCP_TOOL_ACCESS.lower()
    # The flip itself must be stated.
    assert "mcps are not the default" in body, (
        "the no-MCP-by-default declaration is missing"
    )
    # The old inverted preference rule must be gone.
    assert "prefer mcps over" not in body, (
        "the pre-flip 'PREFER MCPs over the OAuth-token pattern' rule "
        "is back — that era ended 2026-10-28"
    )
    # Wrapper-covered services must NOT carry an MCP select: route.
    assert "select:mcp__claude_ai_Slack__" not in MCP_TOOL_ACCESS, (
        "Slack reads regressed to the connector; use slack_api.py"
    )
    assert "select:mcp__claude_ai_ClickUp__" not in MCP_TOOL_ACCESS, (
        "ClickUp regressed to the connector; use clickup.py"
    )
    assert "select:mcp__claude_ai_Read_AI__" not in MCP_TOOL_ACCESS, (
        "Read.AI regressed to the connector; use readai_search.py"
    )
    # The no-wrapper gap must be reported as a named roadmap gap.
    assert "wrapper-parity" in body, (
        "HubSpot/Figma/Webflow/QuickBooks gap must point at the "
        "wrapper-parity roadmap, not a generic 'no access'"
    )
    # Owned-first mapping header present.
    assert "owned paths first" in body, (
        "TASK → TOOL MAPPING must declare owned paths first"
    )


def test_keyword_query_rules_warn_against_single_words():
    """Document the indexing quirk: single broad words ('superhuman')
    don't match; multi-word descriptive queries do."""
    body = MCP_TOOL_ACCESS.lower()
    assert "single broad word" in body or "single-word" in body or \
           "single word" in body, (
        "MCP_TOOL_ACCESS must warn against single-word ToolSearch queries"
    )
    # Mention of the pattern that DOES work
    assert "multi-word" in body or "2+ words" in body or \
           "3-4" in body, (
        "MCP_TOOL_ACCESS must teach the multi-word query pattern that works"
    )


def test_clickup_specifically_called_out_as_failed_connector():
    """ClickUp is in 'failed' status (claude.ai connector). The prompt
    must tell the model not to expect ClickUp tools to be available even
    after select:."""
    body = MCP_TOOL_ACCESS.lower()
    assert "clickup" in body, "ClickUp must be mentioned (it's failed status)"
    assert "failed" in body or "may be in" in body, (
        "MCP_TOOL_ACCESS must flag ClickUp's failed connector status"
    )
