"""D2/S5 — the sensitivity gate on the unified Slack path: Slack's half of
``neo.core.outbound_gate``.

The verdict (:func:`screen`, owner / org-member answered from the store) is
the unified gate's, re-exported so the Slack paths and their tests keep one
name. What is Slack's is the hold's NOTIFICATION: the Block Kit approval card
(``approvals.approval_blocks("slack")`` → :mod:`.approval`, the same card
bot.py's legacy hold posts), the owner's Slack DM target, and the Slack door it leaves through.
The park itself is the shared ``pending_approvals`` row with surface
``slack_gate``, so the release path (``/approve|/deny`` → the approval
poller) is identical whichever path held it.
"""
from __future__ import annotations

import logging
import os
from typing import Optional

from neo.core import outbound_gate
from neo.core.outbound_gate import enabled, is_org_member, is_owner, screen  # noqa: F401

SLUG = "slack"

log = logging.getLogger("neo.slack_gate")


def _approval_card(**kw) -> dict:
    from neo.core import approvals  # type: ignore

    return {"text": "Approval needed",
            "blocks": approvals.approval_blocks(SLUG, **kw)}


def _deliver(**kw):
    from neo.domain.app_plugins.slack import transmit as slack_transmit

    return slack_transmit.post(**kw)


def hold_and_notify_owner(
    store, task: dict, *, channel: str, thread_ts: str,
    requester_email: Optional[str], request_text: str, held_reply: str,
) -> bool:
    """Park a held reply and DM the owner the approval card. True when the
    hold is on record; False means NOTHING was parked — the caller must not
    tell the requester that it was."""
    return outbound_gate.hold_and_notify(
        store, task, slug=SLUG, channel=channel, thread_ts=thread_ts,
        requester_email=requester_email, request_text=request_text,
        held_reply=held_reply, build_card=_approval_card,
        owner_targets=_owner_dm_targets, deliver=_deliver,
    )


def _owner_dm_targets(store, owner_email: str) -> list[str]:
    """Slack ids to DM the approval card to: the owner's, resolved from their
    email, falling back to the configured owner ids. Empty means the hold is
    on record but nobody was pinged — which is why the caller logs it."""
    out: list[str] = []
    if owner_email:
        try:
            from neo.channels.slack import slack_api  # type: ignore

            uid = slack_api.resolve_user(owner_email)
            if uid:
                out.append(uid)
        except Exception:  # noqa: BLE001
            pass
    if not out:
        env = os.environ.get("ALLOWED_SLACK_USER_IDS", "")
        out = [u.strip() for u in env.split(",") if u.strip()][:1]
    return out
