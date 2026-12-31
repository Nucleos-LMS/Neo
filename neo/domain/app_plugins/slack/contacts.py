"""One person, looked up in the workspace."""
from __future__ import annotations

from typing import Any

from neo.domain.contact_card import found, none


def lookup(email: str, name: str, viewer: str = "") -> dict[str, Any]:
    from neo.channels.slack import slack_api

    # Rich path: exact workspace member by email (title + avatar + deep link).
    if email:
        try:
            client = slack_api._client()  # noqa: SLF001 — internal reuse
            resp = client.users_lookupByEmail(email=email)
            u = resp.get("user") or {}
            prof = u.get("profile") or {}
            return found(
                {
                    "name": prof.get("real_name") or u.get("real_name") or u.get("name"),
                    "email": email,
                    "title": prof.get("title"),
                    "avatar": prof.get("image_72"),
                    "handle": f"@{u.get('name')}" if u.get("name") else None,
                },
                url=f"slack://user?team={u.get('team_id')}&id={u.get('id')}",
            )
        except Exception:  # noqa: BLE001 — users_not_found / scope → fuzzy path
            pass
    for hit in slack_api.search_users(email or name, limit=5):
        if not email or (hit.get("email") or "").lower() == email.lower():
            return found({"name": hit.get("name"), "email": hit.get("email")})
    return none()
