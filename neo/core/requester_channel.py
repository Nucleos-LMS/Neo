"""Resolve the best channel to confirm an email draft with the requester.

Part of the email-collaboration model: Neo never replies-all to a thread until
the corporate requester approves the draft — and it reaches that requester on
their preferred, actually-available channel (per user_settings), with email as
the always-available fallback.

    resolve_confirm_channel(store, email) -> "web" | "slack" | "teams" | "email"

Picks the first channel in the user's draft_confirm_channels priority that they
can actually be reached on; falls back to "email".
"""
from __future__ import annotations

import logging

log = logging.getLogger("neo.requester_channel")


def channel_availability(store, user_email: str | None) -> dict:
    """Which confirm channels the requester can actually be reached on."""
    email = (user_email or "").strip().lower()
    avail = {"web": False, "slack": False, "teams": False, "email": bool(email)}
    if not email:
        return avail

    # slack: a resolvable Slack user in the workspace.
    try:
        from neo.channels.slack import slack_api  # lazy: avoid importing the Slack SDK unless needed
        avail["slack"] = bool(slack_api.resolve_user(email))
    except Exception:  # noqa: BLE001
        avail["slack"] = False

    # web: the primary user, a registered web user, or anyone who owns tasks —
    # otherwise a web confirmation would sit unseen. Ownership alone is the
    # wrong proxy: email-thread tasks are owned by the primary user and the
    # requester rides along as a shared participant (multiplayer
    # default), so requesters like a member/a member who confirmed drafts via their
    # shared web tasks in July showed web=False once ownership was checked —
    # silently rerouting them to the owner-gated Slack approval.
    try:
        from neo.core import connections
        is_primary = connections.is_primary(email)
    except Exception:  # noqa: BLE001
        is_primary = False
    is_registered = False
    try:
        is_registered = bool(store.get_user(email))
    except Exception:  # noqa: BLE001
        pass
    try:
        avail["web"] = bool(is_primary or is_registered or store.has_owner_tasks(email))
    except Exception:  # noqa: BLE001
        avail["web"] = bool(is_primary or is_registered)

    # teams: reverse email→Teams-conversation isn't resolvable yet (we only have
    # a conversation reference once someone messages Neo on Teams). v1: treat as
    # unavailable so resolution falls through; revisit when we persist that map.
    avail["teams"] = False

    return avail


def resolve_confirm_channel(store, user_email: str | None) -> str:
    """The channel to confirm a draft on: first available channel in the user's
    priority order, else 'email' (always the fallback)."""
    try:
        settings = store.get_user_settings(user_email)
        prefs = settings.get("draft_confirm_channels") or []
    except Exception:  # noqa: BLE001
        prefs = []
    avail = channel_availability(store, user_email)
    for ch in prefs:
        if avail.get(ch):
            log.info("confirm-channel for %s → %s (avail=%s)", user_email, ch, avail)
            return ch
    return "email"
