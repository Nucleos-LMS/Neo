"""ClickUp: what an app may read through a person's own connection, and the
workspace's members for the contact card."""
from __future__ import annotations

SLUG = "clickup"


def read(person: str, path: str, params: dict):
    """A GET against API v2, as ``person`` (``neo.domain.app_reads``).

    Their own key. The organisation's shared key answers a super admin only:
    an app runs unwatched, and the client would fall back to that key even
    where its owner asks to approve each use."""
    from neo.core import connections
    from neo.domain import org_apps
    from neo.domain.clickup import ClickUpClient

    if connections.own_token_path(person, SLUG) is None and not (
            org_apps._is_super(person)
            and connections.credentials_for(person, SLUG, action="app read").available):
        raise RuntimeError("ClickUp is not connected for you")
    return ClickUpClient(user=person).get(path, **params)


def contact_source():
    from neo.core.app_capabilities import ContactSource
    from neo.core.paths import creds_dir

    from . import contacts

    return ContactSource(
        source=SLUG, label="ClickUp", order=60,
        connected=lambda viewer: all(
            (creds_dir() / f).exists()
            for f in ("clickup_enabled.flag", "clickup_token.json")),
        lookup=contacts.lookup)
