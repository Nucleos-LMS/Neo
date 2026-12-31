"""Regression test for the draft management directives.

Two failures are addressed. Asked about an existing draft, the assistant
created a NEW one instead of finding it, and each turn iterating on the
draft created ANOTHER, so three drafts piled up where one should have been
edited in place.

And asked to "please send that draft", it created and sent a NEW email
with a different body instead of sending the existing draft.

The fix in shared_prompts adds an EMAIL DRAFT MANAGEMENT section with:
  - Find-existing-first rule: list_drafts before create
  - draft_id + thread_id machine-parseable footer in every reply
  - Send-existing rule: never create new on "send it" / "send that"
  - Specific tool patterns (Gmail MCP > Superhuman MCP > OAuth)

These tests pin the directives so a future prompt edit can't drop them
silently.
"""
from __future__ import annotations

import sys
from pathlib import Path


# The per-service recipes these tests pin moved out of the
# always-on block into indexed PROCEDURE skills (skills/global/*.md, read on
# the turn they apply). The corpus below is everything the model is given for
# tool access — the inline block plus those skill bodies — so each rule is
# still asserted to exist where Neo reads it.
from neo.core.shared_prompts import SLACK_PROMPT, tool_access_corpus  # noqa: E402
MCP_TOOL_ACCESS = tool_access_corpus()
from neo.core.shared_prompts import SLACK_PROMPT as _SLACK_INLINE  # noqa: E402
SLACK_PROMPT = _SLACK_INLINE + MCP_TOOL_ACCESS


def test_email_draft_management_section_exists():
    """Section header must be present."""
    assert "EMAIL DRAFT MANAGEMENT" in MCP_TOOL_ACCESS, (
        "MCP_TOOL_ACCESS must contain the EMAIL DRAFT MANAGEMENT section"
    )


def test_directive_find_existing_before_creating():
    """The first rule: search for existing drafts before creating new."""
    body = MCP_TOOL_ACCESS.lower()
    assert "list_drafts" in body or "list drafts" in body, (
        "directive must instruct: list_drafts before creating"
    )
    assert "before creating" in body or "before create" in body


def test_directive_use_draft_id_for_update():
    """create_or_update_draft with the existing draft_id is the right
    way to UPDATE not duplicate."""
    body = MCP_TOOL_ACCESS
    assert "create_or_update_draft" in body
    assert "draft_id" in body


def test_directive_warns_against_type_new_default():
    """Per memory rule (don't recreate Superhuman drafts on update),
    type='new' spawns a duplicate thread. Directive must warn against."""
    body = MCP_TOOL_ACCESS.lower()
    assert 'type="new"' in body or "type='new'" in body
    assert "spawn" in body or "duplicate" in body or "last resort" in body


def test_directive_includes_machine_parseable_footer_format():
    """Every draft reply must include a parseable footer like
    '[draft_id=r1234567 thread_id=18d4abc...]' so the next bg_task
    can find it via Slack thread history."""
    body = MCP_TOOL_ACCESS
    assert "draft_id=" in body
    assert "thread_id=" in body
    assert "machine-parseable" in body or "parseable" in body


def test_directive_handles_send_that_draft():
    """Concrete failure mode pinned: 'send that draft' must NEVER
    create a new email. Find existing → send_draft."""
    body = MCP_TOOL_ACCESS.lower()
    assert "send that draft" in body or "send it" in body
    assert "send_draft" in body or "drafts.send" in body
    # Explicit anti-pattern callout
    assert "never create a new email" in body or \
           "don't silently create a duplicate" in body


def test_directive_states_the_failure_it_prevents():
    """Pinned reference to the failure so the directive's purpose survives
    future prompt edits."""
    assert "edited in place" in MCP_TOOL_ACCESS, (
        "directive should say why the rule was added"
    )
    assert "three drafts" in MCP_TOOL_ACCESS.lower()


def test_full_slack_prompt_contains_draft_management():
    """The composed SLACK_PROMPT (security + MCP + identities + output)
    must carry the new section through to the spawned Claude."""
    assert "EMAIL DRAFT MANAGEMENT" in SLACK_PROMPT
