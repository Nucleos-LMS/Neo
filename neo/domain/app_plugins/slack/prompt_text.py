"""Slack's contributions to the unified prompt text (``neo.core.app_prompts``).

Each key is a ``<<APP:key>>`` slot in ``neo.core.shared_prompts``; the value
is spliced in verbatim (it carries its own separators and line breaks). With
Slack available the assembled prompts are byte-identical to the pre-S4 text
that named Slack inline (pinned by neo/web/tests/test_slack_app_s4.py).

Pure data -- imported while ``shared_prompts`` itself is still importing.
"""
from __future__ import annotations

SLOTS: dict[str, str] = {
    # SECURITY_POLICY: where the requester reached Neo, and how it vouched.
    "surface_names": "a Slack DM, ",
    "surface_auth": "the Slack ACL, ",
    # SECURITY_POLICY / EMAIL_OUTPUT_POLICY rule 7: what the env file holds.
    "env_acl": " (which holds the Slack ACL\n     ALLOWED_USER_IDS)",
    # EMAIL_OUTPUT_POLICY rule 6: surfaces that are not the operator terminal.
    "surface_or": " or Slack",
    # MCP_TOOL_ACCESS: the owned wrapper list + the "no probe" roll call.
    "wrapper_lookups": (
        "Slack lookups → neo/channels/slack/slack_api.py (search_messages,\n"
        "    fetch_dm_history, resolve_user). "
    ),
    "owned_wrappers": "Slack, ",
    # MCP_TOOL_ACCESS intent rule 1: what a person's name resolves to.
    "person_ids": "Slack user_ids",
    "person_resolver": (
        "\n   (use the owned wrapper: `from neo.channels.slack.slack_api import resolve_user`"
        "\n   — it handles names, emails, and aliases)"
    ),
    # CARD_POLICY_INDEX: the send tools a turn must not call + the card file.
    "send_tools": "slack send_dm, ",
    "card_index": "    slack.md     Slack message to anyone but the requester  [slack]\n",
    # EMAIL / WEB output shaping: the markup that is NOT this surface's.
    "email_not_markup": ", not Slack markdown",
    "email_not_links": ", no Slack <URL|text> link syntax",
    "web_not_links": ", never Slack's\n<url|text>",
    # Lists of surfaces / draftable kinds / TOOLS names / prior-work sources.
    "surface_list": "Slack, ",
    "tool_names": "slack, ",
    "prior_work_sources": "Slack + ",
}

SKILL_LABELS: dict[str, str] = {
    "mcp.slack": "Slack MCP",
}

# neo.core.skills_loader: the index row for the "slack" procedure skill, and
# the Slack surface (build_slack_prompt) is one whose model can read a file.
PROCEDURE_INDEX: dict[str, tuple[str, str]] = {
    "slack": ("sending a Slack message or DM through Neo's own wrapper", ""),
}
INDEXED_SURFACES: tuple[str, ...] = ("slack",)
