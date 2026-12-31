"""Compatibility names from before the owner/primary-user rename.

This is the ONE place the original names live. Servers and apps that are
already installed still use them (environment files, stored rows, the
message JSON that web, desktop and mobile clients read), so they must keep
working. Everything else in the code base uses the neutral names; reads
go through the helpers here so an old name is honoured when the new one is
absent and both are sent where a client may be older than the server.

Each string below is allowlisted individually in neo/release/leak_allowlist.json.
"""
from __future__ import annotations

import os
from typing import Any, Iterable, Mapping

# Author / owner-label literal stored in message and settings rows written by
# older versions (and still written for the primary user's own messages).
LEGACY_PRIMARY_AUTHOR = "noah"
# ``send_as`` values that mean "from the user's own mailbox".
LEGACY_SEND_AS_USER = ("user", "noah", "me")
# Old environment names of the primary user's Slack id / DM channel.
LEGACY_ENV_PRIMARY_USER_ID = ("SLACK_NOAH_USER_ID",)
# privacy_posture historically read a different old name than org_people did.
LEGACY_ENV_POSTURE_USER_ID = ("NOAH_USER_ID",)
LEGACY_ENV_PRIMARY_DM = ("SLACK_NOAH_DM_CHANNEL",)
# Old message JSON field: true when the message is the thread owner's own.
LEGACY_MSG_OWNER_FIELD = "is_noah"
# Old command-line flag of tools/enable_ufw.py.
LEGACY_FLAG_OWNER_IP = "--noah-ip"


def env_first(names: Iterable[str]) -> str:
    """First non-empty environment value among ``names`` ('' if none)."""
    for n in names:
        v = (os.environ.get(n) or "").strip()
        if v:
            return v
    return ""


def msg_is_owner(msg: Mapping[str, Any] | None) -> bool:
    """True when a message dict says it is the owner's own message, under
    either the new ``is_owner`` field or the old one (older servers)."""
    m = msg or {}
    if "is_owner" in m:
        return bool(m.get("is_owner"))
    return bool(m.get(LEGACY_MSG_OWNER_FIELD))


def with_legacy_owner_field(d: dict) -> dict:
    """Add the old owner field next to ``is_owner`` so older clients that only
    know the old name keep working. Returns ``d``."""
    d[LEGACY_MSG_OWNER_FIELD] = bool(d.get("is_owner"))
    return d
