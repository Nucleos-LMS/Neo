"""Salesforce, plugged into the platform like any app.

  * :mod:`.connect`           the sign-in routes under ``/auth/salesforce``;
  * :mod:`.setup_check`       the pasted sign-in client, checked before it is saved;
  * :mod:`.contacts`          one person, for the contact card;
  * :mod:`.contacts_browser`  the same through a saved browser session.

The API client is still ``neo.domain.salesforce``."""
from __future__ import annotations

SLUG = "salesforce"


def web_router():
    from .connect import router

    return router


def check_sign_in_client(fields: dict, origin: str):
    from .setup_check import check

    return check(fields, origin)


def contact_source():
    from neo.core.app_capabilities import ContactSource

    from . import contacts

    return ContactSource(
        source=SLUG, label="Salesforce", order=40,
        # PERSONAL: the lookup itself answers "disconnected" for anyone without
        # their own token or a session shared with them; the flat files are the
        # primary's and say nothing about this viewer.
        connected=bool, lookup=contacts.lookup,
        # Its no-token fallback drives a headless browser: only on deep=1.
        browser_fallback=True)
