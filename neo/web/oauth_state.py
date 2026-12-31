"""CSRF ``state`` bookkeeping for the hand-rolled OAuth routes.

Every provider route used to keep its state in ONE session slot::

    request.session["notion_oauth_state"] = state          # start
    if state != request.session.get("notion_oauth_state"):  # callback
        raise HTTPException(400, "state mismatch")

That is last-write-wins, so two overlapping starts destroy the first one.
Real failure (the owner on mobile reconnecting Notion)::

    19:09:44  /auth/notion/start     <- flow #1, state A stored
    19:10:00  /auth/notion/start     <- flow #2, state B REPLACES A
    19:10:46  /auth/notion/callback?state=A   -> 400 {"detail":"state mismatch"}

Nothing was wrong with his session or his cookies; he had simply tapped
Connect twice (the consent page is slow on mobile, so double-tapping is the
natural thing to do) and then finished the first tab. The connect button
was effectively a coin flip.

This module replaces the single slot with a small bounded, TTL'd ring of
in-flight states per provider, so concurrent starts all stay valid until
they are used or expire.

Three properties the routes depend on:

  - ONE-SHOT. ``consume`` removes the state it matched, so a double hit of
    the callback (double-click, refresh, link prefetch) cannot re-exchange
    the same authorization code. An Ory tenant answers code reuse by
    revoking every token already issued from that code, which silently
    killed connections minutes after they were saved. Keeping
    the pop semantics is what prevents that.
  - THE STARTER FINISHES IT. A browser may hold several signed-in accounts
    (``/auth/switch``). A state only counts for the account that was active
    when it was issued, so a connection cannot be filed under another one.
  - EXPLICIT REASSIGNMENT. Starlette's ``Session`` only marks itself
    modified on top-level ``__setitem__``/``__delitem__``; mutating a
    nested dict in place would never be written back to the cookie. Every
    mutation here reassigns ``session[SESSION_KEY]``.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
from typing import Any, MutableMapping

# One key holds every provider's in-flight states, so adding a provider
# needs no new session plumbing.
SESSION_KEY = "oauth_states"

# Enough for a user tapping Connect a few times; small enough that the
# signed session cookie stays well under the 4KB browser limit.
MAX_PER_PROVIDER = 5

# OAuth consent can genuinely take a few minutes — Notion's page-picker in
# particular, where the user chooses which pages to share. Expire on the
# generous side; a state is single-use and bound to this session anyway.
TTL_SECONDS = 30 * 60


def _load(session: MutableMapping[str, Any]) -> dict[str, list]:
    raw = session.get(SESSION_KEY)
    return dict(raw) if isinstance(raw, dict) else {}


def _who(session: MutableMapping[str, Any]) -> str:
    user = session.get("user")
    email = str((user.get("email") if isinstance(user, dict) else "") or "").strip().lower()
    return hashlib.sha256(email.encode()).hexdigest()[:12] if email else ""


def _fresh(entries: Any, now: float) -> list[list]:
    """Drop malformed and expired entries from one provider's ring."""
    out: list[list] = []
    if not isinstance(entries, list):
        return out
    for item in entries:
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            continue
        value, issued_at, who = item
        if not isinstance(value, str) or not isinstance(issued_at, (int, float)):
            continue
        if now - issued_at > TTL_SECONDS:
            continue
        out.append([value, issued_at, who])
    return out


def _store(session: MutableMapping[str, Any], data: dict[str, list]) -> None:
    # Top-level assignment: this is what trips Session.modified and gets the
    # cookie re-signed. Never mutate the nested dict in place.
    session[SESSION_KEY] = {k: v for k, v in data.items() if v}


def issue(session: MutableMapping[str, Any], provider: str) -> str:
    """Mint a CSRF state for ``provider`` and remember it on the session.

    Previously-issued states for the same provider stay valid (bounded by
    ``MAX_PER_PROVIDER`` and ``TTL_SECONDS``), so a second Connect tap does
    not invalidate the tab the user is actually going to finish in.
    """
    now = time.time()
    data = _load(session)
    state = secrets.token_urlsafe(24)
    ring = _fresh(data.get(provider), now)
    ring.append([state, now, _who(session)])
    data[provider] = ring[-MAX_PER_PROVIDER:]
    _store(session, data)
    return state


def has_pending(session: MutableMapping[str, Any], provider: str) -> bool:
    """True if this session started (and has not finished) a flow.

    GitHub's App-install callback is legitimate with no state at all — the
    user can click Install straight from github.com, never touching
    ``/start``. That route uses this to stay lenient in exactly that case
    while still enforcing round-trip on states we minted ourselves.
    """
    return bool(_fresh(_load(session).get(provider), time.time()))


def consume(session: MutableMapping[str, Any], provider: str, state: str | None) -> bool:
    """Validate and burn ``state``. False if unknown, expired, reused, or
    issued to another account of this browser."""
    if not state:
        return False
    now = time.time()
    data = _load(session)
    ring = _fresh(data.get(provider), now)
    me = _who(session)
    kept = [entry for entry in ring
            if not (secrets.compare_digest(entry[0], state) and entry[2] == me)]
    if len(kept) == len(ring):
        return False  # no match — spoofed, expired, already burned, or not this account's
    data[provider] = kept
    _store(session, data)
    return True


# --- PKCE (RFC 7636, S256) ---------------------------------------------------
#
# The verifier proves that whoever finishes a sign-in also began it. The session
# is a signed cookie, which the browser can READ and can send again, so the
# verifier is kept server-side under the state and is gone once it is used.

def _pkce_store(request):
    from .oauth_state_cache import OAuthStateCache
    app_state = request.app.state
    if getattr(app_state, "pkce_store", None) is None:
        app_state.pkce_store = OAuthStateCache()
    return app_state.pkce_store


def _signed_in(request) -> str:
    return ((request.session.get("user") or {}).get("email") or "").strip().lower()


def pkce_begin(request, provider: str, state: str) -> dict[str, str]:
    """A fresh verifier for the sign-in ``state`` names, kept server-side for the
    person signed in. Returns the two parameters for the authorize address."""
    verifier = secrets.token_urlsafe(48)
    _pkce_store(request)._set(f"_pkce_{provider}_{state}",
                              json.dumps([_signed_in(request), verifier]), TTL_SECONDS)
    digest = hashlib.sha256(verifier.encode()).digest()
    return {"code_challenge": base64.urlsafe_b64encode(digest).decode().rstrip("="),
            "code_challenge_method": "S256"}


def pkce_take(request, provider: str, state: str | None) -> str | None:
    """The verifier for ``state``, once, and only for the person who began it.
    None means: do not exchange the code."""
    raw = _pkce_store(request)._pop(f"_pkce_{provider}_{state}") if state else None
    if not raw:
        return None
    person, verifier = json.loads(raw)
    return verifier if person == _signed_in(request) else None


# --- Authlib's own pending-sign-in markers (Google / Microsoft) -------------
#
# ``/auth/<google|microsoft>/login`` and ``/auth/google/connect/<slug>`` go
# through Authlib, which leaves one ``_state_<provider>_<state>`` marker
# (~46 bytes, ~128 on the wire once the cookie is base64'd and signed) in the
# session cookie per start. Authlib only evicts at 10, so a person who retried
# Connect a few times carried a kilobyte of dead markers and pushed the 302
# past nginx's 4 KB proxy buffer (a 502). Every start now
# keeps just the newest ``PENDING_KEEP`` markers for that provider.
PENDING_KEEP = 3


def evict_old_pending(session: MutableMapping[str, Any], provider: str,
                      keep: int = PENDING_KEEP) -> list[str]:
    """Drop all but the newest ``keep - 1`` markers of ``provider`` from
    ``session``, making room for the one about to be added. Returns the
    evicted marker keys so the caller can delete their server-side rows.

    Only ``_state_<provider>_*`` entries that look like Authlib's own markers
    (a dict with a numeric ``exp``) are touched; every other session key (the
    user, the roster, other providers' markers) is left alone. An evicted
    state fails the callback's marker check like any unknown state, so it is
    refused, never matched to another account."""
    prefix = f"_state_{provider}_"
    found = []
    for key in list(session):
        val = session[key]
        if (isinstance(key, str) and key.startswith(prefix)
                and isinstance(val, dict)
                and isinstance(val.get("exp"), (int, float))):
            found.append((val["exp"], key))
    found.sort(reverse=True)
    evicted = [key for _exp, key in found[max(keep - 1, 0):]]
    for key in evicted:
        session.pop(key, None)  # top-level delete: marks the session modified
    return evicted


async def trim_pending(request, provider: str, keep: int = PENDING_KEEP) -> None:
    """``evict_old_pending`` for a request, also deleting the evicted states'
    server-side rows (best effort: an orphan row is harmless, it expires)."""
    evicted = evict_old_pending(request.session, provider, keep)
    cache = getattr(getattr(request.app.state, "oauth", None), "cache", None)
    if not cache:
        return
    for key in evicted:
        try:
            await cache.delete(key)
            # the connect record bound to that state goes with it
            await cache.delete("_connect_google_" + key.split("_", 3)[-1])
        except Exception:  # noqa: BLE001
            pass


def state_from_redirect(resp) -> str | None:
    """The OAuth ``state`` Authlib put in a redirect's Location, if any."""
    from urllib.parse import parse_qs, urlparse
    try:
        vals = parse_qs(urlparse(resp.headers["location"]).query).get("state")
    except Exception:  # noqa: BLE001
        return None
    return vals[0] if vals else None


async def remember_connect(request, state: str, record: dict) -> None:
    """Keep a connect's record server-side under its OAuth state (best effort)."""
    cache = getattr(getattr(request.app.state, "oauth", None), "cache", None)
    if cache and state:
        try:
            await cache.set("_connect_google_" + state, json.dumps(record), 3600)
        except Exception:  # noqa: BLE001
            pass


async def take_connect(request, state: str | None) -> dict | None:
    """Fetch-and-burn the connect record for ``state``; None if there is none."""
    cache = getattr(getattr(request.app.state, "oauth", None), "cache", None)
    if not (cache and state):
        return None
    key = "_connect_google_" + state
    try:
        raw = await cache.get(key)
        await cache.delete(key)
        rec = json.loads(raw) if raw else None
    except Exception:  # noqa: BLE001
        return None
    return rec if isinstance(rec, dict) else None


def public_origin(request, override: str | None = None) -> str:
    """This deployment's public origin, with NO hostname baked into the code.

    Every hand-rolled OAuth route has to name the callback it serves, and a
    redirect_uri that does not match what was registered fails the flow. The
    shipped code used to answer that with ``os.environ.get("VULCAN_PUBLIC_URL")
    or "<the original org's URL>"`` — our org's hostname, in platform code,
    doing the real work on a box where that variable is not even set. Any
    other deployment of this codebase would have registered OAuth clients
    pointing at us.

    Precedence, most explicit first:
      1. an explicit override (a request body's ``origin``, a config row);
      2. ``VULCAN_PUBLIC_URL``;
      3. the reverse proxy's ``X-Forwarded-Proto``/``X-Forwarded-Host``;
      4. the request's own base URL.

    The forwarded headers are trusted because the app binds loopback only
    (``VULCAN_HOST=127.0.0.1``), so nothing reaches it except through the
    local proxy — an external client cannot set them.
    """
    if override and str(override).strip():
        return str(override).strip().rstrip("/")
    env = (os.environ.get("VULCAN_PUBLIC_URL") or "").strip().rstrip("/")
    if env:
        return env
    headers = getattr(request, "headers", {}) or {}
    host = (headers.get("x-forwarded-host") or "").split(",")[0].strip()
    if host:
        proto = (headers.get("x-forwarded-proto") or "").split(",")[0].strip()
        return f"{proto or 'https'}://{host}".rstrip("/")
    return str(request.base_url).rstrip("/")
