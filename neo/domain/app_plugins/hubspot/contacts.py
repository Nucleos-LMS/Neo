"""One person, looked up in the company CRM."""
from __future__ import annotations

import json
import logging
import urllib.request
from typing import Any

from neo.domain.contact_card import disconnected, found, none

log = logging.getLogger("neo.domain.hubspot.contacts")


def api_key(viewer: str) -> str | None:
    """The key this viewer may use: their own, else the shared one when its
    owner lets them. Not knowing is a no."""
    from neo.core import connections
    try:
        grant = connections.credentials_for(viewer or None, "hubspot", action="read")
        if not viewer or not grant.available:
            return None
        blob = json.loads(grant.token_path.read_text())
        # The Apps page saves api_key; files written by hand say access_token.
        return str(blob.get("api_key") or blob.get("access_token") or "").strip() or None
    except Exception:  # noqa: BLE001
        log.warning("contacts: could not check hubspot", exc_info=True)
        return None


def _api(method: str, path: str, key: str, body: dict | None = None) -> dict[str, Any]:
    req = urllib.request.Request(
        f"https://api.hubapi.com{path}",
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode())


_PROPS = [
    "firstname", "lastname", "email", "jobtitle", "company", "phone",
    "hs_linkedin_url", "linkedinbio", "lifecyclestage", "hubspot_owner_id",
]


def _find(email: str, name: str, key: str) -> dict[str, Any] | None:
    """One HubSpot contact record (raw API shape) or None."""
    if email:
        body = {
            "filterGroups": [{"filters": [
                {"propertyName": "email", "operator": "EQ", "value": email}]}],
            "properties": _PROPS,
            "limit": 1,
        }
        resp = _api("POST", "/crm/v3/objects/contacts/search", key, body)
        results = resp.get("results") or []
        if results:
            return results[0]
    if name:
        body = {"query": name, "properties": _PROPS, "limit": 3}
        resp = _api("POST", "/crm/v3/objects/contacts/search", key, body)
        for r in resp.get("results") or []:
            props = r.get("properties") or {}
            if not email or (props.get("email") or "").lower() == email.lower():
                return r
    return None


def lookup(email: str, name: str, viewer: str = "") -> dict[str, Any]:
    key = api_key(viewer)
    if not key:
        return disconnected()
    rec = _find(email, name, key)
    if not rec:
        return none()
    props = rec.get("properties") or {}
    url = None
    try:
        portal = _api("GET", "/account-info/v3/details", key).get("portalId")
        if portal:
            url = f"https://app.hubspot.com/contacts/{portal}/record/0-1/{rec.get('id')}"
    except Exception:  # noqa: BLE001 — deep link is a nice-to-have
        pass
    full_name = " ".join(filter(None, (props.get("firstname"), props.get("lastname")))) or None
    return found(
        {
            "name": full_name,
            "email": props.get("email"),
            "title": props.get("jobtitle"),
            "company": props.get("company"),
            "phone": props.get("phone"),
            "lifecycle": props.get("lifecyclestage"),
            "linkedin": props.get("hs_linkedin_url") or props.get("linkedinbio"),
        },
        url=url,
    )


def profile_link(email: str, name: str, viewer: str) -> str | None:
    """The person's LinkedIn address as stored on their CRM record."""
    key = api_key(viewer)
    rec = _find(email, name, key) if key else None
    props = (rec or {}).get("properties") or {}
    return props.get("hs_linkedin_url") or props.get("linkedinbio")
