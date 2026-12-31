"""LinkedIn, plugged into the contact card. Its connection is a saved browser
session (registry row ``linkedin_browser``); the card's source id stays
``linkedin``."""
from __future__ import annotations

SLUG = "linkedin_browser"


def contact_source():
    from neo.core.app_capabilities import ContactSource

    from . import contacts

    return ContactSource(
        source="linkedin", label="LinkedIn", order=70,
        # A CRM link, the viewer's session, or a search link: always something.
        connected=lambda viewer: True,
        lookup=contacts.lookup, browser_fallback=True)
