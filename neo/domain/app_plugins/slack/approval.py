"""Slack's approval card: the Block Kit DM a data owner gets when Neo holds a
reply for their approval (moved out of ``neo.core.approvals`` in S4).

The unified backbone (signed magic-link tokens, the /approve|/deny URLs, the
per-owner channel preference) stays in ``neo.core.approvals``; it reaches
this module through ``approvals.approval_blocks("slack", ...)``. The old name
``approvals.slack_approval_blocks`` still resolves here.
"""
from __future__ import annotations

import re

from neo.domain.app_plugins.slack.cards import escape

#: Budgets for the ESCAPED text, so the one section stays under Slack's 3000.
_REQ_MAX, _PREV_MAX = 900, 1800

_ZWSP = "\u200b"


def _fit(raw: str, cut: int, limit: int, clean) -> str:
    """``clean(raw[:cut])``, shortened until it fits ``limit``. Inputs with
    nothing to escape come out exactly as before (S4 parity)."""
    raw = raw[:cut]
    out = clean(raw)
    while len(out) > limit and raw:
        raw = raw[: len(raw) - max(1, (len(out) - limit) // 5)]
        out = clean(raw)
    return out


def _clean_request(text: str) -> str:
    """The requester's words as ONE inert quoted line: ``& < >`` escaped (no
    links, no @-pings), newlines collapsed (no forged sections below the
    quote), backticks and ``*`` defused (no fences, no forged bold labels)."""
    one_line = re.sub(r"\s*[\r\n]+\s*", " ", text)
    return escape(one_line).replace("`", "ˋ").replace("*", "∗")


def _clean_held(text: str) -> str:
    """The held reply, kept verbatim-looking INSIDE its fence: ``& < >``
    escaped, and every backtick followed by a zero-width space so no run of
    three can close the fence early."""
    return escape(text).replace("`", "`" + _ZWSP)


def _slack_id(v: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", str(v or ""))


def approval_blocks(
    *, requester_id: str, channel_id: str, request_text: str,
    held_preview: str, approve_url: str, deny_url: str,
) -> list[dict]:
    # Both texts used to go into mrkdwn raw, so a requester
    # could forge a benign "Held reply" plus an "Approve here" phishing link
    # above the real one, and the held reply's own ``` and <!here> broke out.
    req = _fit(request_text or "", 300, _REQ_MAX, _clean_request)
    prev = _fit(held_preview or "", 600, _PREV_MAX, _clean_held)
    requester_id, channel_id = _slack_id(requester_id), _slack_id(channel_id)
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": (
            f":lock: *Approval needed* — <@{requester_id}> asked in <#{channel_id}>:\n"
            f"> {req}\n\n*Held reply (not shared yet):*\n```{prev}```"
        )}},
        {"type": "actions", "elements": [
            {"type": "button", "style": "primary",
             "text": {"type": "plain_text", "text": "Approve"}, "url": approve_url},
            {"type": "button", "style": "danger",
             "text": {"type": "plain_text", "text": "Deny"}, "url": deny_url},
        ]},
    ]
