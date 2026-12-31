"""Free personal accounts: sign-up by code, onboarding, BYOK, invites (3695).

  * ``GET  /signup``                       the sign-up page (404 when closed)
  * ``POST /auth/code/start``              {identifier}: email or phone
  * ``POST /auth/code/verify``             {identifier, code}: signs in
  * ``GET  /api/me/onboarding``            personal? how turns are paid, invites
  * ``POST /api/me/ai-key``                {provider, api_key}: own key (BYOK)
  * ``DELETE /api/me/ai-key/{provider}``
  * ``GET  /api/me/invites``               invites matching email or phone
  * ``POST /api/me/invites/{id}/accept``   join this workspace
  * ``GET|POST /api/org/invites``          admins list / create invites

Everything that creates an account is gated by the org setting
``personal_signup_enabled`` (off by default). The payer rule itself lives in
the one router (spawn_options.auth_env), not here.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .auth import _templates, _user_from_session

_REPO = str(Path(__file__).resolve().parents[3])
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from neo.core import passwords, personal_accounts as pa  # noqa: E402

router = APIRouter()
log = logging.getLogger("neo.web.personal")

# Per-address limits on top of the per-identifier ones in personal_accounts.
START_LIMITER = passwords.RateLimiter(limit=20, window=60 * 60)
VERIFY_LIMITER = passwords.RateLimiter(limit=30, window=15 * 60)


def _store(request: Request):
    return request.app.state.store


def _addr(request: Request) -> str:
    return "ip:" + (request.client.host if request.client else "?")


def _me(request: Request) -> str:
    u = _user_from_session(request) or {}
    return (u.get("email") or "").strip().lower()


def _closed():
    return JSONResponse({"error": "signup_closed"}, status_code=404)


async def _body(request: Request) -> dict:
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


@router.get("/signup", response_class=HTMLResponse)
def signup_page(request: Request):
    if not pa.signup_enabled(_store(request)):
        return HTMLResponse("Not found", status_code=404)
    return _templates(request).TemplateResponse(request, "signup.html", {})


@router.post("/auth/code/start")
async def code_start(request: Request):
    store = _store(request)
    if not pa.signup_enabled(store):
        return _closed()
    addr = _addr(request)
    if START_LIMITER.blocked(addr):
        return JSONResponse({"error": "Too many attempts. Try again later."},
                            status_code=429)
    START_LIMITER.fail(addr)
    ident = str((await _body(request)).get("identifier") or "")
    try:
        out = pa.start_code(ident, db=store)
    except pa.Throttled as e:
        return JSONResponse({"error": str(e)}, status_code=429,
                            headers={"Retry-After": str(e.retry_after or 60)})
    except pa.SendFailed as e:
        return JSONResponse({"error": str(e)}, status_code=503)
    except pa.SignupError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return {"ok": True, "kind": out["kind"], "expires_at": out["expires_at"]}


@router.post("/auth/code/verify")
async def code_verify(request: Request):
    store = _store(request)
    if not pa.signup_enabled(store):
        return _closed()
    addr = _addr(request)
    if VERIFY_LIMITER.blocked(addr):
        return JSONResponse({"error": "Too many attempts. Try again later."},
                            status_code=429)
    data = await _body(request)
    try:
        out = pa.verify_code(str(data.get("identifier") or ""),
                             str(data.get("code") or ""), store=store)
    except pa.SignupError as e:
        VERIFY_LIMITER.fail(addr)
        return JSONResponse({"error": str(e)}, status_code=400)
    from .password_auth import mint_session
    mint_session(request, out["email"], "signup")
    return {"ok": True, "email": out["email"], "created": out["created"],
            "next": "/app/onboarding"}


@router.get("/api/me/onboarding")
def me_onboarding(request: Request):
    me = _me(request)
    if not me:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    return pa.onboarding_state(me, store=_store(request))


@router.post("/api/me/ai-key")
async def me_ai_key(request: Request):
    me = _me(request)
    if not me:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    data = await _body(request)
    try:
        pa.set_byok_key(me, str(data.get("provider") or ""),
                        str(data.get("api_key") or ""), db=_store(request))
    except pa.SignupError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return pa.onboarding_state(me, store=_store(request))


@router.delete("/api/me/ai-key/{provider}")
def me_ai_key_delete(request: Request, provider: str):
    me = _me(request)
    if not me:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    pa.clear_byok_key(me, provider, db=_store(request))
    return pa.onboarding_state(me, store=_store(request))


@router.get("/api/me/invites")
def me_invites(request: Request):
    me = _me(request)
    if not me:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    return {"invites": pa.onboarding_state(me, store=_store(request))["invites"]}


@router.post("/api/me/invites/{invite_id}/accept")
def me_invite_accept(request: Request, invite_id: str):
    me = _me(request)
    if not me:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    try:
        out = pa.accept_invite(me, invite_id, store=_store(request))
    except pa.SignupError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    sess = request.session.get("user")
    if isinstance(sess, dict):
        sess = dict(sess, role=out["role"])
        request.session["user"] = sess
    return {"ok": True, **out}


@router.get("/api/org/invites")
def org_invites(request: Request):
    me = _me(request)
    if not me:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    role = ((_store(request).get_user(me) or {}).get("role") or "").lower()
    if role not in ("super_admin", "owner", "admin"):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    return {"invites": pa.list_invites(db=_store(request))}


@router.post("/api/org/invites")
async def org_invite_create(request: Request):
    me = _me(request)
    if not me:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    data = await _body(request)
    try:
        inv = pa.create_invite(by=me, role=str(data.get("role") or "member"),
                               email=str(data.get("email") or ""),
                               phone=str(data.get("phone") or ""),
                               store=_store(request))
    except PermissionError as e:
        return JSONResponse({"error": str(e)}, status_code=403)
    except pa.SignupError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return {"ok": True, "invite": inv}


def register_router(app) -> None:
    app.include_router(router)
    try:
        app.state.templates.env.globals["signup_open"] = (
            lambda: pa.signup_enabled(app.state.store))
    except Exception:  # noqa: BLE001 — no templates, no link
        pass
