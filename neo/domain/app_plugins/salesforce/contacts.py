"""One person, looked up in the viewer's own CRM seat."""
from __future__ import annotations

from typing import Any

from neo.domain.contact_card import deferred, disconnected, found, none


def lookup(email: str, name: str, viewer: str = "",
           browser: bool = True) -> dict[str, Any]:
    """PERSONAL: the viewer's own Salesforce token, else a browser session the
    shared-session rule lets them use. Never the primary's by default.

    ``browser=False`` (the card's first paint) never launches the headless
    fallback: it answers ``pending`` + ``deferred`` instead (the
    browser path once held card opens for 3.6s)."""
    if not viewer:
        return disconnected()
    from neo.domain.salesforce import (
        SalesforceAuthError,
        SalesforceConfig,
        SalesforceDisabled,
        find_contact,
    )

    try:
        cfg = SalesforceConfig.load(user=viewer)
        # The resolver falls back to the SHARED (primary's) token when the
        # viewer has none of their own — usable only if it was shared with
        # them, the same rule as every browser session.
        from neo.domain.salesforce import SalesforceClient, _token_file
        if cfg.token_path == _token_file():
            from neo.core import connections
            if connections.shared_session_denial(viewer, "salesforce"):
                raise SalesforceDisabled("shared Salesforce token not shared with viewer")
        rows = find_contact(email or name, limit=5, client=SalesforceClient(cfg))
    except (SalesforceDisabled, SalesforceAuthError):
        # No OAuth token — fall back to the owner's browser session (drives a
        # headless tab, since a web sid can't call the REST API directly).
        if not browser:
            return deferred()
        from . import contacts_browser

        res = contacts_browser.resolve(email, name, user=viewer)
        if res.get("status") == "needs_login":
            return disconnected()
        return res
    match = None
    for r in rows:
        if not email or (r.get("Email") or "").lower() == email.lower():
            match = r
            break
    if not match:
        return none()
    account = (match.get("Account") or {}).get("Name")
    url = f"{cfg.instance_url.rstrip('/')}/lightning/r/Contact/{match.get('Id')}/view"
    return found(
        {
            "name": match.get("Name"),
            "email": match.get("Email"),
            "title": match.get("Title"),
            "company": account,
            "phone": match.get("Phone"),
        },
        url=url,
    )
