"""Regression test for shared_prompts.py composition order.

Regression: when PRE_PROVISIONED_IDENTITIES preceded MCP_TOOL_ACCESS in the
prompt, the model pattern-matched on the fat OAuth Python example and wrongly
reported a connector as missing, though its tools were in the registry.
Reordering MCP
*before* IDENTITIES fixed the hallucination.

This test pins the contract: SLACK_PROMPT must always
have MCP_TOOL_ACCESS appearing BEFORE PRE_PROVISIONED_IDENTITIES so the
model anchors on MCPs as the primary tool path.

(VOICE_PROMPT / VOICE_OUTPUT_POLICY were the removed dual-loop voice agent's
prompt; since deleted. A call's turns are web turns plus the per-turn
SPOKEN_TURN_RULE.)
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from neo.core.shared_prompts import (  # noqa: E402
    SECURITY_POLICY,
    MCP_TOOL_ACCESS,
    PRE_PROVISIONED_IDENTITIES,
    SLACK_OUTPUT_POLICY,
    SLACK_PROMPT,
)

# Per-service recipes moved from the always-on block into indexed
# PROCEDURE skills; the corpus is the inline block plus those bodies — what a
# turn that touches the service actually reads.
from neo.core.shared_prompts import tool_access_corpus as _tool_access_corpus  # noqa: E402
MCP_TOOL_ACCESS = _tool_access_corpus()
from neo.core.shared_prompts import MCP_TOOL_ACCESS as _MCP_INLINE  # noqa: E402  (the always-on block itself)
from neo.core.shared_prompts import SLACK_PROMPT as _SLACK_INLINE  # noqa: E402
SLACK_PROMPT = _SLACK_INLINE + MCP_TOOL_ACCESS



def _identities_text(primary: str) -> str:
    """The IDENTITIES block for an org whose primary user has one
    pre-provisioned, always-on, full-scope token. Newer trees render it from
    ``provisioned_identity`` rows; older ones ship a static constant."""
    from neo.core import shared_prompts as _sp
    render = getattr(_sp, "render_pre_provisioned", None)
    if render is None:
        return PRE_PROVISIONED_IDENTITIES
    return render([{"email": primary, "token_file": "oauth_tokens.json",
                    "primary": True, "scopes": "gmail.readonly + drive + calendar"}])

def test_slack_prompt_has_mcp_before_identities():
    """The pattern-matching bug: model anchors on whichever section comes
    first. MCP must precede IDENTITIES so MCPs are the primary path."""
    mcp_pos = SLACK_PROMPT.index(_MCP_INLINE)
    id_pos = SLACK_PROMPT.index(PRE_PROVISIONED_IDENTITIES)
    assert mcp_pos < id_pos, (
        "_MCP_INLINE must precede PRE_PROVISIONED_IDENTITIES — "
        "see 2026-05-04 commit comment in shared_prompts.py"
    )


def test_both_prompts_start_with_security_policy():
    """SECURITY_POLICY must lead so refuse-rules apply before any
    capability advertisement."""
    assert SLACK_PROMPT.startswith(SECURITY_POLICY)


def test_security_policy_is_shared_byte_for_byte():
    """Unified-engine invariant: both channels enforce identical security."""
    # Both prompts must contain the exact same SECURITY_POLICY string
    assert SECURITY_POLICY in SLACK_PROMPT


def test_security_policy_forbids_credential_paths():
    """Spot-check that the security policy still names the credential
    paths it must protect (refuse rules 5 + 6 + 7)."""
    # Rule 6 names the deployment's credential dir as an absolute path.
    m = re.search(r"delete any file under\s+(/\S+?)/\.", SECURITY_POLICY)
    assert m, "SECURITY_POLICY rule 6 no longer names a credential dir"
    # Rule 7 names the deployment's env file (where the ACL lives) as an
    # absolute path, rendered from the install layout.
    m7 = re.search(r"7\. Modify\s+(/\S+?\.env)\b", SECURITY_POLICY)
    assert m7, "SECURITY_POLICY rule 7 no longer names the env file"
    must_contain = [
        "oauth_tokens",                           # rule 6
        "_enabled.flag",                          # rule 6
        "ALLOWED_USER_IDS",                       # rule 7
    ]
    for needle in must_contain:
        assert needle in SECURITY_POLICY, f"SECURITY_POLICY missing: {needle!r}"


def test_mcp_block_teaches_toolsearch():
    """The whole reason we have an MCP_TOOL_ACCESS block: deferred tool
    schemas need ToolSearch. Without this teaching, the model
    confabulates 'MCP not loaded'."""
    # Must teach: (1) ToolSearch is the tool, (2) schemas are fetched on
    # demand (not preloaded), (3) the SCHEMA word so the model knows what's missing
    needles = ["ToolSearch", "fetched on demand", "schema"]
    for n in needles:
        assert n.lower() in MCP_TOOL_ACCESS.lower(), (
            f"MCP_TOOL_ACCESS lost teaching keyword: {n!r}"
        )


def test_mcp_block_routes_email_to_superhuman():
    """The exact bug we fixed today (oauth_tokens.json vs _gmail.json
    confusion): Gmail reads should route to Superhuman MCP first, not
    OAuth tokens. The block must say so explicitly."""
    assert "Superhuman" in MCP_TOOL_ACCESS
    # And tell model to PREFER MCP over OAuth (this is the order-fix)
    assert "PREFER" in MCP_TOOL_ACCESS or "prefer" in MCP_TOOL_ACCESS


def test_identities_block_points_primary_at_full_scope_token():
    """The 'oauth_tokens_gmail.json sounds like primary but isn't' trap.
    The IDENTITIES block must point Alex's PRIMARY identity at
    oauth_tokens.json (which has gmail.readonly), not the calendar+compose
    stub at oauth_tokens_gmail.json."""
    # Find the line for the primary user (always-on primary). The test org's
    # primary comes from conftest; the block is rendered from an identity row.
    primary = os.environ["ECHO_PRIMARY_USER"]
    primary_line = None
    for line in _identities_text(primary).splitlines():
        if primary in line and "always-on" in line:
            primary_line = line
            break
    assert primary_line, "primary identity line not found in IDENTITIES block"
    assert "oauth_tokens.json" in primary_line, (
        "primary identity must point at oauth_tokens.json (full scope), "
        "not oauth_tokens_gmail.json (calendar+compose only)"
    )


def test_slack_prompt_does_not_carry_the_spoken_turn_rule():
    """Cross-contamination guard: the spoken-turn rule is PER TURN, added
    only on a live call — never part of a static surface prompt."""
    from neo.core.shared_prompts import SPOKEN_TURN_RULE
    assert SPOKEN_TURN_RULE not in SLACK_PROMPT
    assert "phonetic" not in SLACK_PROMPT.lower()
