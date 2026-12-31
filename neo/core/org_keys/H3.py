"""Org settings owned by the web app / tools / SPA.

Every value here used to be hardcoded in the web app, tools/ or the SPA.
``org_config.REGISTRY`` merges this file (neo/core/org_keys/*.py); each entry
is ``key: (type, default, description, admin_only)``. Defaults are NEUTRAL:
an install that never sets a key gets the feature off or generic wording,
never another organization's value.
"""
from __future__ import annotations

KEYS = {
    # -- persona / brand --------------------------------------------------
    # -- people / routing -------------------------------------------------
    "clickup_known_assignees": (str, "", "Comma-separated first names the "
                                "ClickUp task form offers as quick assignees. "
                                "Empty = no shortcuts (resolve any name).", True),
    "legal_contact_email": (str, "", "Contact address printed on the privacy "
                            "and terms pages. Empty = the primary user.", False),
    "m365_admin_emails": (str, "", "Comma-separated Microsoft accounts whose "
                          "sign-in token is a privileged directory-admin "
                          "identity (kept in its own slot).", True),
    "google_secondary_identities": (str, "", "JSON list of org-level secondary "
                                    "Google identities the connect flow may "
                                    "link: [{slug, expected_account, scopes, "
                                    "display_name}]. Empty = none.", True),
    "brand_org_logo_domain": (str, "", "Mail domain whose logo marks an "
                              "internal meeting with no client. Empty = the "
                              "first allowed email domain.", True),
}
