"""One person, looked up in the workspace's members."""
from __future__ import annotations

import logging
from typing import Any

from neo.domain.contact_card import disconnected, found, none

log = logging.getLogger("neo.domain.clickup.contacts")


def _refused(viewer: str) -> bool:
    """This reads through the org's one sign-in, so its owner's choice of who
    may use it holds here too. Not knowing is a no."""
    from neo.core import connections
    try:
        return bool(connections.shared_session_denial(viewer or None, "clickup"))
    except Exception:  # noqa: BLE001
        log.warning("contacts: could not check clickup", exc_info=True)
        return True


def lookup(email: str, name: str, viewer: str = "") -> dict[str, Any]:
    from neo.domain.clickup import ClickUpDisabled, find_member

    if _refused(viewer):
        return disconnected()
    try:
        hits = find_member(email or name)
    except ClickUpDisabled:
        return disconnected()
    for m in hits or []:
        if not email or (m.get("email") or "").lower() == email.lower():
            return found(
                {
                    "name": m.get("username"),
                    "email": m.get("email"),
                    "avatar": m.get("profilePicture"),
                    "note": "ClickUp workspace member",
                }
            )
    return none()
