"""Contract tests for the primary user's triage procedure.

The failure these cover: triage drafts a reply AFTER the primary user has
already replied, and the draft is an orphan (a new, disconnected thread
instead of an in-thread reply). The procedure must therefore (1) fetch the
full thread before drafting, (2) skip the draft and reclassify as FYI when
the most recent message is from the primary user, (3) create every reply draft against the
existing thread, and (4) forbid orphan drafts.

WHERE THE PROCEDURE LIVES: the primary user's triage prompt is ORG DATA (who
they are, their voice, who to CC), so it is the global org skill
``triage-primary``, not a literal in triage.py. These tests pin its contract
when an operator points ``TRIAGE_PRIMARY_SKILL_FILE`` at the skill body (an
export of the org's row); with no body available they skip. The in-tree
wiring (skill first, neutral read-only prompt otherwise) is pinned by
``test_triage_primary_skill.py``.
"""
from __future__ import annotations

import sys
from pathlib import Path


from neo.domain import triage  # noqa: E402


import os  # noqa: E402

import pytest  # noqa: E402

_SKILL_FILE = os.environ.get("TRIAGE_PRIMARY_SKILL_FILE", "")
PROMPT = Path(_SKILL_FILE).read_text() if _SKILL_FILE and Path(_SKILL_FILE).is_file() else ""
PRIMARY = (os.environ.get("ECHO_PRIMARY_USER") or "").strip().lower()

pytestmark = pytest.mark.skipif(
    not PROMPT, reason="no triage-primary skill body (set TRIAGE_PRIMARY_SKILL_FILE)")


def test_skip_draft_when_primary_already_replied():
    """When the most recent message in the thread is from
    the primary user (or a SENT/DRAFTS label) with a timestamp later
    than the incoming ask, the prompt MUST forbid drafting and require
    reclassification as FYI with an 'already replied' note."""
    body = PROMPT
    body_lower = body.lower()

    # Pre-flight gate must exist and require full-thread fetch.
    assert "pre-flight" in body_lower or "pre flight" in body_lower, (
        "PROMPT must define a pre-flight step before drafting"
    )
    assert "full thread" in body_lower or "full_thread" in body_lower

    # The skip-when-the-primary-user-already-replied rule.
    if PRIMARY:
        assert PRIMARY in body_lower
    assert "do not draft" in body_lower, (
        "PROMPT must explicitly say DO NOT DRAFT when the primary user already replied"
    )

    # FYI reclassification with the 'already replied' note format.
    assert "already replied" in body_lower, (
        "PROMPT must instruct reclassifying as FYI with the "
        "'<name> already replied at <ts>' note"
    )
    assert "fyi" in body_lower



def test_draft_uses_graph_with_in_reply_to():
    """All reply drafts MUST be created in-thread, never as orphans.

    MECHANISM CHANGED: the primary mailbox
    moved to Microsoft 365, so Gmail for that address is dormant and a
    Gmail draft would never surface in Outlook. Drafting therefore moved
    from ``gmail_create_draft(thread_id=...)`` to
    ``ms_graph.GraphClient.create_draft(in_reply_to=<source msg id>)``,
    which uses Graph's createReply and threads server-side.

    The invariant this test was written to protect — every reply draft is
    tied to the existing thread, and orphan drafts are forbidden — is
    unchanged, so it is pinned against the Graph mechanism here. Gmail is
    now explicitly the FORBIDDEN path, which this also pins.
    """
    body = PROMPT
    body_lower = body.lower()

    # The mandated drafting path is the owned MS Graph wrapper.
    assert "GraphClient" in body, (
        "PROMPT must tell Claude to draft via ms_graph.GraphClient"
    )
    assert "create_draft" in body_lower, (
        "PROMPT must explicitly name the create_draft call"
    )

    # Must require the thread linkage on every reply draft.
    assert "in_reply_to" in body_lower, (
        "PROMPT must require in_reply_to so the draft threads correctly"
    )
    assert "always pass in_reply_to" in body_lower, (
        "PROMPT must require ALWAYS passing in_reply_to on reply drafts"
    )

    # Gmail is now the forbidden path for work mail, not the mandated one.
    assert "never gmail" in body_lower, (
        "PROMPT must forbid Gmail drafts for the O365 work mailbox"
    )
    assert "do not fall back to gmail" in body_lower, (
        "PROMPT must forbid falling back to Gmail when Graph is down"
    )

    # In-place update instead of duplicate drafts, and no orphans.
    assert "in place" in body_lower or "in-place" in body_lower
    assert "update_draft" in body_lower, (
        "PROMPT must require updating an existing draft rather than "
        "creating a duplicate"
    )
    assert "orphan" in body_lower


def test_full_thread_context_used_in_draft():
    """When the most recent message IS still the incoming ask, but
    earlier thread messages contain useful context, the draft must
    incorporate that context — NOT be drafted from the isolated inbox
    message alone."""
    body = PROMPT
    body_lower = body.lower()

    # Must require fetching the full thread. Now the work
    # mailbox is O365, so the thread read is a Graph conversationId query
    # (was gmail_get_thread / superhuman_get_thread when mail was on Gmail).
    assert "GraphClient" in body, (
        "PROMPT must direct Claude to read the thread via ms_graph.GraphClient"
    )
    assert "conversationid" in body_lower, (
        "PROMPT must key the full-thread fetch on the message's "
        "conversationId, which is how Graph groups a thread"
    )
    assert "full thread" in body_lower, (
        "PROMPT must mandate fetching the FULL THREAD before drafting"
    )

    # Must explicitly forbid drafting from the isolated message.
    assert (
        "isolated" in body_lower
        or "in isolation" in body_lower
    ), "PROMPT must forbid drafting from the isolated inbox message"

    # Must require using upthread context when the incoming ask IS
    # still the latest message but earlier context is relevant.
    assert (
        "earlier" in body_lower
        or "upthread" in body_lower
        or "prior thread" in body_lower
    ), "PROMPT must say to use earlier/upthread context in the draft body"


def test_orphan_drafts_forbidden_and_no_alternative_draft_tool():
    """Orphan drafts are the failure mode this ticket exists to close.

    Originally the orphan-spawner was named explicitly:
    ``superhuman_create_or_update_draft(type='new')``. Now
    the prompt no longer offers ANY draft tool other
    than the MS Graph wrapper, so there is no type='new' variant left to
    forbid by name — the rule became categorical, which is strictly
    stronger than the old named prohibition.

    Pinned here: (1) orphan drafts are forbidden outright, (2) the thread
    linkage that prevents them is mandatory, (3) MS Graph is the ONLY
    sanctioned draft path, and (4) the Superhuman orphan-spawner has not
    crept back in as an alternative.
    """
    body = PROMPT
    body_lower = body.lower()

    # (1) Explicit forbid of the orphan outcome, with the definition intact.
    assert "orphan drafts" in body_lower and "forbidden" in body_lower, (
        "PROMPT must state outright that orphan drafts are forbidden"
    )
    assert "brand-new conversation" in body_lower, (
        "PROMPT must keep the DEFINITION of an orphan (a draft on a new "
        "conversation when the source is an existing one)"
    )

    # (2) The mechanism that prevents it.
    assert "always pass in_reply_to" in body_lower, (
        "PROMPT must mandate in_reply_to, the anti-orphan linkage"
    )

    # (3) Exactly one sanctioned draft path.
    assert "all drafts must be created via the" in body_lower and \
           "ms graph wrapper" in body_lower, (
               "PROMPT must make MS Graph the ONLY sanctioned draft path"
           )

    # (4) The original orphan-spawning tool must not reappear as an option.
    assert "create_or_update_draft" not in body_lower, (
        "superhuman_create_or_update_draft spawns orphan drafts "
        "outside the thread — it must not return as a draft path"
    )


def test_prompt_still_references_existing_invariants():
    """Defensive: edits to the PROMPT for this fix must not regress the
    existing contracts (em-dash rule, sign-off, no auto-send guardrail)."""
    body = PROMPT
    assert "em dashes" in body.lower() or "em-dashes" in body.lower()
    assert "Best," in body and "Thanks," in body
    assert "NEVER AUTO-SEND" in body, (
        "the no-auto-send guardrail must remain"
    )
