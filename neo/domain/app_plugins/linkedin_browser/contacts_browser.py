"""The contact card's browser path: one typeahead request from a signed-in
origin. There is no people-lookup API; the internal ``voyager`` endpoints are
the only lookup surface and need the ``li_at`` session."""
from __future__ import annotations

import logging
import urllib.parse
from typing import Any

from neo.domain import contacts_browser

log = logging.getLogger("neo.contacts_browser")

# One call: the person-typeahead. LinkedIn rate-limits automated requests
# (it has answered 429 on a home connection too),
# so we make exactly ONE request per lookup, cache hard upstream, and fall
# back to a plain people-search link on any non-200.
_FETCH_JS = """
async ({keywords}) => {
  try {
    const m = document.cookie.match(/JSESSIONID="?([^";]+)/);
    const csrf = m ? m[1] : '';
    const url = 'https://www.linkedin.com/voyager/api/typeahead/hitsV2'
      + '?keywords=' + encodeURIComponent(keywords)
      + '&origin=OTHER&q=type&type=PEOPLE&useCase=';
    const r = await fetch(url, {
      headers: {'accept': 'application/json', 'csrf-token': csrf,
                'x-restli-protocol-version': '2.0.0'},
      credentials: 'include',
    });
    const text = await r.text();
    let body = null;
    try { body = JSON.parse(text); } catch (e) { body = null; }
    return {status: r.status, body};
  } catch (e) { return {status: -1, body: null}; }
}
"""


def search_link(email: str, name: str) -> dict[str, Any]:
    term = name or (email.split("@")[0].replace(".", " ") if email else "")
    if not term:
        return {"status": "none"}
    return {
        "status": "link",
        "profile": {"note": "Search LinkedIn"},
        "url": "https://www.linkedin.com/search/results/people/?keywords="
        + urllib.parse.quote(term),
    }


def resolve(email: str, name: str, user: str | None = None) -> dict[str, Any]:
    """Resolve a person's LinkedIn profile URL via a single voyager typeahead
    when a valid session exists; otherwise hand back a people-search link (the
    behavior that needs no auth). Never burns more than one request."""
    email = (email or "").strip()
    name = (name or "").strip()
    keywords = name or (email.split("@")[0].replace(".", " ") if email else "")
    if not keywords:
        return {"status": "none"}
    state = contacts_browser._load_storage_state("linkedin", user)
    if state is None:
        # No session at all → the search link still works with zero auth.
        return search_link(email, name)

    if not contacts_browser._BROWSER_LOCK.acquire(timeout=contacts_browser._LOCK_TIMEOUT_S):
        return search_link(email, name)
    try:
        return _run(state, email, name, keywords)
    except Exception as e:  # noqa: BLE001
        log.warning("linkedin browser lookup failed: %s", type(e).__name__)
        return search_link(email, name)
    finally:
        contacts_browser._BROWSER_LOCK.release()


def _run(state, email: str, name: str, keywords: str) -> dict[str, Any]:
    with contacts_browser.page(state) as page:
        try:
            page.goto("https://www.linkedin.com/feed/",
                      wait_until="domcontentloaded", timeout=contacts_browser.NAV_TIMEOUT_MS)
        except Exception:  # noqa: BLE001 — redirect loop when logged out
            return search_link(email, name)
        landed = (page.url or "").lower()
        if "login" in landed or "authwall" in landed or "checkpoint" in landed:
            return search_link(email, name)
        res = page.evaluate(_FETCH_JS, {"keywords": keywords})
        status = (res or {}).get("status")
        body = (res or {}).get("body")
        if status != 200 or not isinstance(body, dict):
            # 401/429/999 → don't hammer; the search link is the safe answer.
            return search_link(email, name)
        hit = _first_person(body)
        if not hit:
            return search_link(email, name)
        return {"status": "found", "profile": {"name": hit.get("name"),
                                               "note": "LinkedIn profile"},
                "url": hit.get("url")}


def _first_person(body: dict[str, Any]) -> dict[str, Any] | None:
    """Pull the first PEOPLE hit (name + public profile URL) out of a voyager
    typeahead response. The shape varies by rollout, so we walk defensively."""
    elements = body.get("elements") or body.get("data", {}).get("elements") or []
    for el in elements:
        target = el.get("target") or {}
        # A person hit carries a publicIdentifier somewhere in the target union.
        pub = (
            target.get("publicIdentifier")
            or (target.get("com.linkedin.voyager.typeahead.TypeaheadProfile") or {})
            .get("publicIdentifier")
        )
        text = el.get("text") or {}
        name = text.get("text") if isinstance(text, dict) else None
        if pub:
            return {"name": name, "url": f"https://www.linkedin.com/in/{pub}/"}
    return None
