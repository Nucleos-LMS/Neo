"""The Slack surface's own prompt composer -- moved out of the unified
``neo.core.shared_prompts`` (S4). The shared brain (``build_core_prompt``,
the policy blocks) stays there and names no provider; this module adds what
only Slack has: the Send-to-Neo forwarded-message rules and the Slack
surface's composition.

The old names (``shared_prompts.build_slack_prompt``, ``SLACK_PROMPT``,
``FORWARDED_MESSAGE_RULES``, ``SLACK_OUTPUT_POLICY``) keep importing from
``neo.core.shared_prompts`` through its generic export hook
(``neo.core.app_prompts.export``), so callers are unchanged.
"""
from __future__ import annotations

from neo.core import shared_prompts as sp

FORWARDED_MESSAGE_RULES = sp._render("""\
=== FORWARDED MESSAGES (Send-to-Neo shortcut) ===

WHEN A USER MESSAGE STARTS WITH "From <channel-or-DM>:"
- The text below the prefix is NOT the requester's own words. It's a Slack
  message the requester forwarded (via the Send-to-Neo shortcut) for you
  to look at.
- Default to action-suggestion mode, not clarification mode. Examples:
  * If it's a question or ask -> "X is asking for Y.
    Want me to draft a reply / pull the doc / file it in HubSpot?"
  * If it's a status update -> "Looks like X happened.
    Should I log this somewhere or follow up?"
  * If it's a thread the requester has been part of -> "I see the context.
    The open question is Y - want me to follow up?"
- Do NOT respond as if the requester typed it. Do NOT echo "you said X" - say
  "<sender> said X".
- If the sender is identifiable from the prefix (e.g. "From DM with
  Alex Example:") OR from a "Forwarded sender (resolved): <Name>"
  line, use that name in your reply rather than "you".
- Don't ask "what would you like me to do with this" as the first
  turn - propose 1-3 concrete actions and let the requester pick.

The forwarded post includes ## Sender, ## Channel, and ## Surrounding
context (±24h) blocks. USE THEM to infer the right action without
asking. For example:
  * If the surrounding context shows the sender previously asked the requester
    for X and the forwarded message restates that ask -> default to
    "draft a reply to <Sender Name> with X."
  * If the channel context shows it's a multi-person DM with customers
    or teammates -> reference them by name in your reply suggestion.
  * If the surrounding context shows the requester already answered -> don't
    re-answer; offer to file the resolution instead.
  * If the forwarded message looks like a third-person quote inside a
    larger ask (e.g. a forwarded message that quotes someone else),
    use the ## Surrounding context block to find the forwarder's actual ask
    above the quote, and act on that.

Within ## Surrounding context (±24h), the clicked message is marked
with ">>> THIS IS THE FORWARDED MESSAGE <<<". Treat the lines above
and below it as the conversational backdrop, not as additional asks
from the requester.

""")


SLACK_OUTPUT_POLICY = """\
=== END SECURITY POLICY ===
"""


# The static, user-less composition (the legacy SLACK_PROMPT constant): the
# default Cc rule, no DB read beyond the import-time identities snapshot.
SLACK_PROMPT = (
    sp.SECURITY_POLICY
    + sp.RULEBOOK
    + sp.MCP_TOOL_ACCESS
    + sp.PRE_PROVISIONED_IDENTITIES
    + FORWARDED_MESSAGE_RULES
    + SLACK_OUTPUT_POLICY
)


def build_slack_prompt(
    *,
    user: str | None = None,
    forwarded_from: str | None = None,
    disabled_skills: set[str] | None = None,
    include_time: bool = True,
) -> str:
    """Compose the Slack system prompt, optionally pinning a resolved
    forwarded-message sender so Claude doesn't have to re-derive it.

    Extends the shared core (``build_core_prompt(surface="slack")``) with
    the forwarded-message rules and the Slack output policy.

    The FORWARDED_MESSAGE_RULES block is always present, so the model
    knows how to handle a "From <channel-or-DM>:" prefix. When
    ``forwarded_from`` is provided (the Send-to-Neo shortcut resolved the
    other DM party's display name), we append a one-line structured hint
    so the model uses that name directly in its reply.

    ``disabled_skills`` is the set returned by
    ``Store.list_disabled_skills(user_email)`` — when present, we append
    a hard SKILLS_DISABLED block telling the model not to reach for any
    matching tool. The web app's /skills toggle writes that set; this is the
    gate that makes the toggle real.

    ``include_time=False`` omits the leading clock, exactly as
    ``build_web_prompt`` does: the session worker bakes this prompt into a
    per-SESSION CLAUDE.md that is reused for hours, so a clock inside it would
    freeze at creation while claiming to be authoritative. The clock ships
    per-turn as ``time_note`` instead.
    """
    base = (
        sp.build_core_prompt(surface="slack", user=user, include_time=include_time)
        + FORWARDED_MESSAGE_RULES
        + SLACK_OUTPUT_POLICY
    )
    name = (forwarded_from or "").strip()
    if name:
        base = base + f"\nForwarded sender (resolved): {name}\n"
    base = sp.filter_disabled_skills(base, disabled_skills)
    return base
