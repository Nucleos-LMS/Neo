"""Settings > General > Delete my account.

    GET  /api/me/account/deletion   what would go, what is handed over
    POST /api/me/account/delete     {"confirm": "DELETE", "password": "..."}
    POST /api/me/account/hand-over  {"to": "...", "confirm": "HAND OVER", "password": "..."}

They act on the signed-in person and take no address for that: there is no
way to name somebody else. (``to`` is who becomes main owner after them.)
The person proves it is them with their password, or (when they sign in with
Google, Microsoft or a code) by having signed in a few minutes ago.
"""
from __future__ import annotations

import logging
import time

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from neo.core import passwords
from neo.web import account_deletion as deletion
from neo.web import owner_handover
from neo.web.session_guard import signed_in_at
from neo.web.turn_auth import INJECTED_MARK, JOB_MARK

from .auth import LOGIN_HINT_COOKIE, _user_from_session, multi_user_enabled
from .password_auth import _body, _store, password_enabled

log = logging.getLogger("neo.account_deletion")
router = APIRouter()

RECENT_SECS = 15 * 60
_NO_STORE = {"Cache-Control": "no-store"}


def _err(code: str, status: int, **more) -> JSONResponse:
    return JSONResponse({"error": code, **more}, status_code=status, headers=_NO_STORE)


def _person(request: Request):
    """(email, None) for a human in their own signed-in browser."""
    if not multi_user_enabled():
        return None, _err("not_available", 404)
    raw = request.session.get("user")
    user = _user_from_session(request)
    if not user or not isinstance(raw, dict):
        return None, _err("unauthenticated", 401)
    if raw.get(INJECTED_MARK) or raw.get(JOB_MARK):
        # Neo working for this person must never be able to press this.
        return None, _err("human_only", 403)
    email = (user.get("email") or "").strip().lower()
    if not email or email != (raw.get("email") or "").strip().lower():
        return None, _err("unauthenticated", 401)
    return email, None


def _proof(request: Request, store, email: str) -> str:
    """'password' | 'recent' (nothing more needed) | 'sign_in_again'."""
    if password_enabled(store) and passwords.has_password(email, db=store):
        return "password"
    age = time.time() - signed_in_at(request.session)
    return "recent" if 0 <= age <= RECENT_SECS else "sign_in_again"


async def _prove(request: Request, store, email: str, data: dict) -> JSONResponse | None:
    """None when it is them; otherwise what to answer."""
    proof = await run_in_threadpool(_proof, request, store, email)
    if proof == "sign_in_again":
        return _err("sign_in_again", 403)
    if proof == "password":
        key = f"e:{email}"
        if passwords.EMAIL_LIMITER.blocked(key):
            return _err("rate_limited", 429)
        # Counted before it is checked: checking takes a moment, and guesses
        # sent together would all get past a count that comes after.
        passwords.EMAIL_LIMITER.fail(key)
        given = data.get("password")
        if not isinstance(given, str) or not await run_in_threadpool(
                lambda: passwords.verify(email, given, db=store)):
            return _err("password_wrong", 403)
        passwords.EMAIL_LIMITER.clear(key)
    return None


@router.get("/api/me/account/deletion")
def deletion_preview(request: Request):
    email, err = _person(request)
    if err:
        return err
    store = _store(request)
    out = deletion.preview(store, email)
    if out["blocked"] == "main_owner":
        out["hand_over"] = owner_handover.options(store, email)
    return JSONResponse({**out, "proof": _proof(request, store, email),
                         "confirm_word": deletion.CONFIRM_WORD}, headers=_NO_STORE)


@router.post("/api/me/account/delete")
async def delete_my_account(request: Request):
    email, err = await run_in_threadpool(_person, request)
    if err:
        return err
    if "application/json" not in (request.headers.get("content-type") or "").lower():
        return _err("json_required", 415)   # a plain cross-site form cannot send this
    data = await _body(request)
    if data.get("confirm") != deletion.CONFIRM_WORD:
        return _err("confirm_wrong", 400)
    store = _store(request)
    err = await _prove(request, store, email, data)
    if err:
        return err
    try:
        did = await run_in_threadpool(deletion.begin, store, email)
    except deletion.Blocked as e:
        return _err("ownership_first", 409, reason=str(e))
    _leave(request, email)
    deletion.start(store, did)
    active = (request.session.get("user") or {}).get("email")
    resp = JSONResponse({"ok": True, "active": active}, headers=_NO_STORE)
    resp.delete_cookie(LOGIN_HINT_COOKIE, path="/")
    return resp


@router.post("/api/me/account/hand-over")
async def hand_over(request: Request):
    """The main owner makes another super admin the main owner."""
    email, err = await run_in_threadpool(_person, request)
    if err:
        return err
    if "application/json" not in (request.headers.get("content-type") or "").lower():
        return _err("json_required", 415)
    data = await _body(request)
    if data.get("confirm") != owner_handover.CONFIRM_WORD:
        return _err("confirm_wrong", 400)
    to = data.get("to")
    if not isinstance(to, str) or not to.strip():
        return _err("cannot_take", 400)
    store = _store(request)
    err = await _prove(request, store, email, data)
    if err:
        return err
    base = getattr(store, "_base", None) or store
    try:
        await run_in_threadpool(owner_handover.hand_over, base, email, to)
    except owner_handover.Refused as e:
        return _err("cannot_hand_over", 409, reason=str(e))
    owner_handover.start_finish(base)
    return JSONResponse({"ok": True, "main_owner": to.strip().lower()}, headers=_NO_STORE)


def _leave(request: Request, email: str) -> None:
    """Take this person out of the browser's sign-ins; others signed in on
    the same browser stay."""
    left = [a for a in (request.session.get("accounts") or [])
            if isinstance(a, dict) and a.get("email") and a["email"].lower() != email]
    request.session.clear()
    if left:
        request.session["accounts"] = left
        request.session["user"] = dict(left[-1])


def register_router(app: FastAPI) -> None:
    app.include_router(router)
