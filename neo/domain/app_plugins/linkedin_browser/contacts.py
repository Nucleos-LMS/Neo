"""One person's public profile."""
from __future__ import annotations

from typing import Any

from neo.core import app_capabilities
from neo.domain.contact_card import deferred, found

from . import contacts_browser


def lookup(email: str, name: str, viewer: str = "",
           browser: bool = True) -> dict[str, Any]:
    """LinkedIn has no people-lookup API. Prefer a stored profile URL from the
    CRM record; then the owner's browser session (one gentle voyager typeahead);
    otherwise hand back a people-search deep link.

    ``browser=False`` (the card's first paint) stops before the browser: it
    returns the search link flagged ``deferred`` so the card can ask for the
    resolved profile with ``deep=1`` without waiting on it."""
    for source in app_capabilities.contact_sources():
        if source.profile_link is None:
            continue
        try:
            url = source.profile_link(email, name, viewer)
        except Exception:  # noqa: BLE001 — a broken CRM is "no stored link"
            continue
        if url and "linkedin.com" in url:
            if not url.startswith("http"):
                url = f"https://{url.lstrip('/')}"
            return found({"name": name or email, "note": "Profile from CRM"}, url=url)
    if not browser:
        return deferred(contacts_browser.search_link(email, name))
    # Browser-session resolution (returns a real profile when a session is
    # live; otherwise degrades to the search link below — never raises).
    return contacts_browser.resolve(email, name, user=viewer)
