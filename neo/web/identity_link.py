"""One person = one user record, whichever login they used.

If every sign-in upserts a ``users`` row for the RAW login email, a person
with two addresses becomes two users: the second address lands as a fresh
``member`` with its own tasks, its own turn user and none of their role, and
tasks created there are invisible from their real account. The alias map
(``user_aliases`` + the connections registry) already says which addresses
belong to one person; the login path has to ask it.

This module is that question, asked at sign-in:

* A login email that resolves (``identity.resolve_email``) to a DIFFERENT
  address that has a users row signs in AS that user: its email, id and
  role. The login address is kept as ``login_email``; no second row is made.
* A brand-new identity whose display name matches an existing user on a
  DIFFERENT domain is NOT
  silently created. The person gets a link step: prove the existing account
  by signing in with it (the link is then written), or choose a separate
  account explicitly. Nothing about the existing user is disclosed.
* A signed-in user may link another login by starting an intent and then
  signing in with it within ``INTENT_TTL`` seconds. Both identities are
  proven by a real sign-in in the same browser session; a link never
  demotes an identity with a higher role than the account it joins.
"""
from __future__ import annotations

import logging
import time
from typing import Any

log = logging.getLogger(__name__)

INTENT_KEY = "link_intent"
PENDING_KEY = "link_pending"
DECLINED_KEY = "link_declined"
INTENT_TTL = 600

_ROLE_RANK = {"guest": 0, "member": 1, "admin": 2, "super_admin": 3, "owner": 3}


def role_rank(role: str | None) -> int:
    return _ROLE_RANK.get((role or "member").strip().lower(), 1)


def _norm(e: str | None) -> str:
    return (e or "").strip().lower()


def _norm_name(n: str | None) -> str:
    n = " ".join((n or "").split()).lower()
    return "" if (not n or "@" in n) else n


def _canonical(store, email: str) -> str:
    try:
        from neo.core import identity
        return _norm(identity.resolve_email(email, store=store)) or email
    except Exception:  # noqa: BLE001 — resolution failure: the raw email
        log.warning("identity_link: resolve_email failed", exc_info=True)
        return email


def _name_matches(store, login_email: str, name: str | None) -> bool:
    want = _norm_name(name)
    if not want:
        return False
    try:
        rows = store.list_users()
    except Exception:  # noqa: BLE001
        return False
    dom = login_email.rpartition("@")[2]
    # Same name at the SAME domain is two coworkers, not one person's second
    # login; a second login is the other-domain case (personal vs work).
    return any(_norm(r.get("email")) != login_email
               and _norm(r.get("email")).rpartition("@")[2] != dom
               and (r.get("role") or "member") != "guest"   # never someone's main account
               and _norm_name(r.get("name")) == want
               for r in rows)


def start_intent(session: dict, *, canonical: str | None = None,
                 pending: str | None = None, now: int | None = None) -> None:
    session[INTENT_KEY] = {"canonical": _norm(canonical) or None,
                           "pending": _norm(pending) or None,
                           "at": int(now if now is not None else time.time())}


def _fresh_intent(session: dict, now: int) -> dict | None:
    it = session.pop(INTENT_KEY, None)
    if not isinstance(it, dict):
        return None
    try:
        if now - int(it.get("at") or 0) > INTENT_TTL:
            return None
    except (TypeError, ValueError):
        return None
    return it


def _apply_intent(store, session: dict, login: str, now: int) -> str | None:
    """Write the alias an intent asked for. Returns a refusal reason or None."""
    it = _fresh_intent(session, now)
    if not it:
        return None
    canon, pending = it.get("canonical"), it.get("pending")
    if canon and canon != login:
        target = store.get_user(canon)
        mine = store.get_user(login)
        if not target:
            return "link_target_missing"
        if mine and role_rank(mine.get("role")) > role_rank(target.get("role")):
            log.warning("identity_link_refused reason=would_demote")
            return "would_demote"
        store.add_alias(login, canon, source="self-link")
        log.info("identity_link_added kind=canonical")
    elif pending and pending != login:
        if store.get_user(pending):
            return "pending_has_account"
        if not store.get_user(login):
            return "link_target_missing"
        store.add_alias(pending, login, source="self-link")
        log.info("identity_link_added kind=pending")
    return None


def resolve_login(store, session: dict, login_email: str, name: str | None,
                  provider: str, *, now: int | None = None) -> dict[str, Any]:
    """Decide who a successful sign-in IS.

    Returns ``{"action": "signin", "user": {...}}`` or
    ``{"action": "link_required"}`` (no users row was written).
    """
    ts = int(now if now is not None else time.time())
    login = _norm(login_email)
    refusal = _apply_intent(store, session, login, ts)

    canon = _canonical(store, login)
    row = None
    if canon != login:
        row = store.get_user(canon)
        if row:
            # Refresh last_seen only; the canonical row keeps its own name.
            row = store.upsert_user(canon, None, None) or row
    if row is None:
        canon = login
        existing = store.get_user(login)
        if (existing is None
                and _norm(session.get(DECLINED_KEY)) != login
                and _name_matches(store, login, name)):
            session[PENDING_KEY] = {"email": login, "name": name,
                                    "provider": provider, "at": ts}
            log.info("identity_link_required provider=%s", provider)
            return {"action": "link_required"}
        row = store.upsert_user(login, name, provider)
    session.pop(DECLINED_KEY, None)
    user = {
        "email": canon,
        "name": row.get("name") or name or canon,
        "provider": provider,
        "user_id": row.get("id"),
        "role": row.get("role"),
    }
    if canon != login:
        user["login_email"] = login
    out = {"action": "signin", "user": user}
    if refusal:
        out["link_refused"] = refusal
    return out


def take_pending(session: dict, now: int | None = None) -> dict | None:
    p = session.get(PENDING_KEY)
    if not isinstance(p, dict) or not p.get("email"):
        return None
    ts = int(now if now is not None else time.time())
    if ts - int(p.get("at") or 0) > INTENT_TTL:
        session.pop(PENDING_KEY, None)
        return None
    return p
