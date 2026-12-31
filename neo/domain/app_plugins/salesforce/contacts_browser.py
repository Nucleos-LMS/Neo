"""The contact card's browser path: SOQL from inside a signed-in tab.

The web ``sid`` session cookie is NOT accepted as a REST bearer token (the API
returns ``Bad_OAuth_Token``). A web session can only drive the REST Data API
from *inside a logged-in tab*, via a same-origin ``fetch`` that carries the
``sid`` cookie. The session must have been made from THIS server's IP (the
streamed-browser connect with the server runtime), or the org rejects it."""
from __future__ import annotations

import logging
import os
from typing import Any

from neo.domain import contacts_browser

log = logging.getLogger("neo.contacts_browser")

_API_VERSION = "v59.0"


def instance_url() -> str:
    """The org's Salesforce My Domain: env SALESFORCE_INSTANCE_URL, else the
    org setting ``domain_salesforce_instance_url``; '' = not configured."""
    v = (os.environ.get("SALESFORCE_INSTANCE_URL") or "").strip()
    if not v:
        from neo.domain import org_people
        v = org_people.setting("domain_salesforce_instance_url")
    return v.rstrip("/")


def _soql_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


# Run entirely in the page: fetch the REST query with the session cookie, so
# the org sees a first-party UI request (a bare bearer replay is rejected).
_FETCH_JS = """
async ({apiBase, soql}) => {
  try {
    const r = await fetch(apiBase + '/query/?q=' + encodeURIComponent(soql),
      {headers: {'Accept': 'application/json'}, credentials: 'include'});
    const text = await r.text();
    let body = null;
    try { body = JSON.parse(text); } catch (e) { body = text.slice(0, 300); }
    return {status: r.status, body};
  } catch (e) { return {status: -1, body: String(e)}; }
}
"""


def _contact_query(email: str, name: str) -> str:
    fields = "Id, Name, Email, Phone, Title, Account.Name"
    if email:
        needle = _soql_escape(email)
        where = f"Email = '{needle}'"
    else:
        needle = _soql_escape(name)
        where = f"Name LIKE '%{needle}%'"
    return (
        f"SELECT {fields} FROM Contact WHERE {where} "
        f"ORDER BY LastModifiedDate DESC LIMIT 5"
    )


def resolve(email: str, name: str, user: str | None = None) -> dict[str, Any]:
    """Look up a Salesforce Contact by email (exact) or name (LIKE), driving a
    headless browser loaded with the saved session. Returns a card-row dict."""
    email = (email or "").strip()
    name = (name or "").strip()
    if not email and not name:
        return {"status": "none"}
    state = contacts_browser._load_storage_state("salesforce", user)
    if state is None:
        return {"status": "needs_login"}

    if not contacts_browser._BROWSER_LOCK.acquire(timeout=contacts_browser._LOCK_TIMEOUT_S):
        return {"status": "error", "error": "contact lookup is busy; retry"}
    try:
        return _run(state, email, name)
    except Exception as e:  # noqa: BLE001 — a broken lookup must not 500 the card
        log.warning("salesforce browser lookup failed: %s", type(e).__name__)
        return {"status": "error", "error": type(e).__name__}
    finally:
        contacts_browser._BROWSER_LOCK.release()


def _run(state, email: str, name: str) -> dict[str, Any]:
    with contacts_browser.page(state) as page:
        base = instance_url()
        if not base:
            return {"status": "error",
                    "error": "Salesforce instance not configured — set "
                             "domain_salesforce_instance_url in Settings"}
        page.goto(base + "/",
                  wait_until="domcontentloaded", timeout=contacts_browser.NAV_TIMEOUT_MS)
        page.wait_for_timeout(1500)  # let any client-side auth bounce settle
        landed = (page.url or "").lower()
        if "login" in landed.split("my.salesforce.com")[-1][:12] or "/login" in landed:
            return {"status": "needs_login"}
        res = page.evaluate(_FETCH_JS, {
            "apiBase": f"/services/data/{_API_VERSION}",
            "soql": _contact_query(email, name),
        })
        status = (res or {}).get("status")
        body = (res or {}).get("body")
        if status == 401 or (isinstance(body, list) and body
                             and body[0].get("errorCode") == "INVALID_SESSION_ID"):
            return {"status": "needs_login"}
        if status != 200 or not isinstance(body, dict):
            return {"status": "error", "error": f"salesforce http {status}"}
        records = body.get("records") or []
        match = None
        for r in records:
            if not email or (r.get("Email") or "").lower() == email.lower():
                match = r
                break
        if not match:
            return {"status": "none"}
        account = (match.get("Account") or {}).get("Name")
        url = f"{base}/lightning/r/Contact/{match.get('Id')}/view"
        profile = {
            "name": match.get("Name"),
            "email": match.get("Email"),
            "title": match.get("Title"),
            "company": account,
            "phone": match.get("Phone"),
        }
        return {"status": "found", "profile": {k: v for k, v in profile.items() if v},
                "url": url}
