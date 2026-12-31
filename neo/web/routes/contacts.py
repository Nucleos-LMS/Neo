"""Unified contacts engine — federated per-source person lookup.

Clicking a name/email anywhere in the Neo UI opens a contact card. The card
lazily resolves that person against EACH connected data source (Office 365,
Google/Gmail history, and every app with a ``contact_source()`` hook) via one
cheap request per source, so a slow/broken source never blocks the others.

Contract (session-cookie auth, JSON only):
  GET /api/contacts/sources
      → {"sources": [{"slug","label","connected"}]}
  GET /api/contacts/lookup?source=<slug>&email=<addr>&name=<display name>
      → {"source", "status": "found"|"none"|"link"|"disconnected"|"error",
         "profile": {...normalized fields...}, "url": <deep link>, "error"}

WHOSE DATA (contacts come from the viewer's own accounts): every source is
either COMPANY or PERSONAL.

  * COMPANY sources are org directories: the M365 tenant directory and a chat
    workspace, for any signed-in user (member or guest); a task workspace, for
    whoever may use that shared sign-in (connections.shared_session_denial).
  * A company CRM answers through the viewer's own key, or the shared one when
    its owner lets them use it (connections.credentials_for).
  * PERSONAL sources read one person's own account: Gmail history, Outlook
    correspondents (/me/people), a saved browser session. These answer ONLY for the person whose account it is. The
    primary's mailbox tokens answer only for the primary; browser sessions go
    through ``social_browser.load(user=viewer)``, which applies the shared-
    session rule (connections.shared_session_denial). Anyone else sees
    "disconnected", never somebody else's data.

The cache is keyed per viewer, so one person's result is never served to
another. Every lookup is best-effort: wrapper/credential failures degrade to
a JSON status, never a 500. Endpoints are sync ``def`` on purpose — FastAPI runs
them in its threadpool, which is exactly right for the blocking wrappers.
"""
from __future__ import annotations

import json
import logging
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from neo.domain.contact_card import found, none

log = logging.getLogger("neo.web.contacts")

router = APIRouter(prefix="/api/contacts")

from neo.core.paths import creds_dir as _neo_creds_dir  # instance layout
from neo.core.paths import creds_dir_at_import as _creds_dir_at_import  # import-time: logs, never raises
CREDS = _creds_dir_at_import()
_REPO_ROOT = Path(__file__).resolve().parents[3]


def _unauth() -> JSONResponse:
    return JSONResponse({"error": "unauthenticated"}, status_code=401)


def _user(request: Request) -> dict[str, Any] | None:
    return request.session.get("user")


def _viewer(user: dict[str, Any] | None) -> str:
    return str((user or {}).get("email") or "").strip().lower()


#: Google connections that can be a person's OWN mailbox, in preference
#: order: the per-user row anyone connects, then the primary's legacy token
#: (which resolves as "own" for the primary only).
GOOGLE_OWN_SLUGS = ("google_personal", "google_primary")
_GMAIL_READ_SCOPES = (
    "https://mail.google.com/",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
)


def own_gmail_token(viewer: str) -> Path | None:
    """The viewer's OWN Google token that can read Gmail, else None.

    Personal mail history is answered from the viewer's own account or not at
    all: never the instance's primary mailbox on someone
    else's behalf. A connected Google without a Gmail read scope is skipped —
    it cannot answer, and the next own account might."""
    from neo.core import connections
    for slug in GOOGLE_OWN_SLUGS:
        tp = connections.own_token_path(viewer, slug, action="contacts_lookup")
        if tp is None:
            continue
        try:
            blob = json.loads(tp.read_text())
        except Exception:  # noqa: BLE001 — unreadable == not usable
            continue
        scopes = blob.get("scope") or blob.get("scopes") or ""
        scopes = scopes.split() if isinstance(scopes, str) else list(scopes)
        if any(sc in _GMAIL_READ_SCOPES for sc in scopes):
            return tp
    return None


def own_graph(viewer: str):
    """GraphClient on the viewer's OWN Microsoft 365, else None."""
    from neo.domain.ms_graph import client_for
    return client_for(viewer)


# ---------------------------------------------------------------------------
# Per-source lookup cache: repeat card opens should be instant, and a card
# re-render must not hammer external APIs. Keyed by (viewer, source, email,
# name): results depend on WHOSE accounts answered, so never share across users.
# ---------------------------------------------------------------------------

_CACHE: dict[tuple[str, ...], tuple[float, dict[str, Any]]] = {}
_CACHE_TTL = 600.0
_CACHE_LOCK = threading.Lock()


def _cache_get(key: tuple[str, ...]) -> dict[str, Any] | None:
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if not hit:
            return None
        ts, payload = hit
        if time.time() - ts > _CACHE_TTL:
            _CACHE.pop(key, None)
            return None
        return payload


def _cache_put(key: tuple[str, ...], payload: dict[str, Any]) -> None:
    with _CACHE_LOCK:
        if len(_CACHE) > 512:
            _CACHE.clear()
        _CACHE[key] = (time.time(), payload)


# ---------------------------------------------------------------------------
# Source lookups. Each returns the response dict (without "source" — the
# endpoint stamps that). Raising is fine; the endpoint maps it to an error.
# ---------------------------------------------------------------------------


def _tenant_company() -> str:
    """Company label for a member of the org's own M365 tenant."""
    from ..org_settings import get as _org_get
    org = str(_org_get("org_name", "") or "").strip()
    return f"{org} (tenant member)" if org else "Tenant member"


def _lookup_office365(email: str, name: str, viewer: str = "") -> dict[str, Any]:
    """COMPANY: the tenant directory (resolve_user) answers for everyone.
    PERSONAL: /me/people is a mailbox's own correspondents, so that leg reads
    the VIEWER's own Microsoft 365 connection, never the primary's."""
    from neo.domain.ms_graph import GraphClient

    g = GraphClient()
    if email:
        u = g.resolve_user(email)
        if u:
            return found(
                {
                    "name": u.get("displayName"),
                    "email": u.get("mail") or u.get("userPrincipalName"),
                    "title": u.get("jobTitle"),
                    "company": _tenant_company(),
                    "phone": (u.get("businessPhones") or [None])[0] or u.get("mobilePhone"),
                    "location": u.get("officeLocation"),
                },
                url=f"https://teams.microsoft.com/l/chat/0/0?users={urllib.parse.quote(email)}",
            )
    # External person: relevance-ranked Outlook contacts / correspondents —
    # personal, so it is the VIEWER's own mailbox or nothing.
    mine = own_graph(viewer)
    if mine is None:
        return none()
    for q in filter(None, (email, name)):
        for hit in mine.search_people(q, limit=5):
            if not email or (hit.get("email") or "").lower() == email.lower():
                return found(
                    {"name": hit.get("name"), "email": hit.get("email"),
                     "note": "Known correspondent (Outlook people)"},
                )
    return none()


def _lookup_google(email: str, name: str, viewer: str = "") -> dict[str, Any]:
    """Gmail history with ``email`` in the VIEWER's own Google mailbox — mail
    from before a move to Microsoft 365 lives only there, so "have we ever
    corresponded" resolves against Gmail.

    PERSONAL: the viewer's own connected Google (``google_personal``, or the
    primary's legacy token for the primary), or "disconnected"."""
    tok_path = own_gmail_token(viewer)
    if tok_path is None:
        return {"status": "disconnected"}
    if not email:
        return none()
    from neo.domain.mail_adapters import GmailMail

    # GmailMail._build refreshes with the client that ISSUED the token.
    gmail = GmailMail._build(tok_path)  # noqa: SLF001 — shared credential recipe
    q = f"from:{email} OR to:{email}"
    resp = gmail.users().messages().list(userId="me", q=q, maxResults=3).execute()
    msgs = resp.get("messages") or []
    if not msgs:
        return none()
    meta = (
        gmail.users()
        .messages()
        .get(userId="me", id=msgs[0]["id"], format="metadata",
             metadataHeaders=["From", "Subject", "Date"])
        .execute()
    )
    headers = {h["name"]: h["value"] for h in meta.get("payload", {}).get("headers", [])}
    return found(
        {
            "name": name or None,
            "email": email,
            "note": f"~{resp.get('resultSizeEstimate', len(msgs))} emails in Gmail archive",
            "last_subject": headers.get("Subject"),
            "last_date": headers.get("Date"),
        },
        url=f"https://mail.google.com/mail/u/0/#search/{urllib.parse.quote(q)}",
    )


# ---------------------------------------------------------------------------
# Sources: source id → label, connected-check, lookup fn
# ---------------------------------------------------------------------------

SOURCES: dict[str, dict[str, Any]] = {
    "office365": {
        "label": "Office 365",
        "connected": lambda v="": (CREDS / "ms_graph_enabled.flag").exists()
        and (CREDS / "ms_graph_token.json").exists(),
        "lookup": _lookup_office365,
    },
    "google": {
        "label": "Google",
        "personal": True,
        # The viewer's own Google with Gmail read, nobody else's.
        "connected": lambda v="": own_gmail_token(v) is not None,
        "lookup": _lookup_google,
    },
}


def _sources() -> dict[str, dict[str, Any]]:
    """The mailbox sources above, then the apps', in card order."""
    from neo.core import app_capabilities
    out = dict(SOURCES)
    for c in app_capabilities.contact_sources():
        out.setdefault(c.source, {"label": c.label, "connected": c.connected,
                                  "lookup": c.lookup,
                                  "browser_fallback": c.browser_fallback})
    return out


@router.get("/sources")
def list_sources(request: Request):
    user = _user(request)
    if not user:
        return _unauth()
    viewer = _viewer(user)
    out = []
    for slug, spec in _sources().items():
        try:
            connected = bool(spec["connected"](viewer))
        except Exception:  # noqa: BLE001
            connected = False
        out.append({"slug": slug, "label": spec["label"], "connected": connected})
    return JSONResponse({"sources": out})


@router.get("/lookup")
def lookup(request: Request, source: str, email: str = "", name: str = "",
           deep: int = 0):
    """One person in one source. The default call is what a card open makes:
    it never launches a headless browser (a source with a browser fallback
    answers from an API, the cache, or a ``deferred`` placeholder). ``deep=1`` is the opt-in
    the card sends after first paint for a ``deferred`` row; only it may run
    the browser resolvers behind neo/domain/contacts_browser.py (those
    once held card opens for 3.6-8.6s behind one browser lock)."""
    user = _user(request)
    if not user:
        return _unauth()
    viewer = _viewer(user)
    spec = _sources().get(source)
    if spec is None:
        return JSONResponse({"error": f"unknown source: {source}"}, status_code=404)
    email = (email or "").strip().lower()
    name = (name or "").strip()
    if not email and not name:
        return JSONResponse({"error": "email or name required"}, status_code=400)

    try:
        connected = bool(spec["connected"](viewer))
    except Exception:  # noqa: BLE001
        connected = False
    if not connected:
        return JSONResponse({"source": source, "status": "disconnected"})
    # Asked first, so taking an account away (or adding one) shows at once.
    key = (viewer, source, email, name.lower())
    cached = _cache_get(key)
    if cached is not None:
        return JSONResponse(cached)

    kwargs: dict[str, Any] = {}
    if spec.get("browser_fallback"):
        kwargs["browser"] = bool(deep)
    try:
        result: dict[str, Any] = spec["lookup"](email, name, viewer, **kwargs)
    except Exception as e:  # noqa: BLE001 — a broken source must not 500 the card
        log.warning("contacts: %s lookup failed for %s", source, email or name, exc_info=True)
        result = {"status": "error", "error": str(e)[:200]}
    result["source"] = source
    # Don't cache transient errors — the next open should retry. Nor a
    # deferred placeholder: the deep answer is what belongs in the cache.
    if result.get("status") != "error" and not result.get("deferred"):
        _cache_put(key, result)
    return JSONResponse(result)


def register_router(app) -> None:
    app.include_router(router)
