"""Email + password sign-in (Neo onboarding, contract decision 7).

  * ``POST /auth/password/login``           form or JSON {email, password, next}
  * ``POST /api/me/password``               signed-in user: {current, new}
  * ``POST /api/org/users/{email}/password`` admin: set ({password}) or reset
                                            (no body -> one-time temp password,
                                            must_change)
  * ``DELETE /api/org/users/{email}/password`` admin: remove password sign-in
  * ``GET|POST /forgot``                    "Forgot password?": always the same
                                            neutral reply; mails a reset link
                                            only to a member with a password
  * ``GET|POST /reset?token=``              choose a new password with that link

Everything is gated by the org setting ``auth_password_enabled`` (404 when
off, so an instance that only does SSO exposes no password surface at all).
A password can only sign in an existing MEMBER (users row); admins create
members through the org page or /setup, never by signing in.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from ..session_guard import keep_signed_in
from .auth import (
    _revoke_app_tokens, _templates, _user_from_session, safe_next)

_REPO = str(Path(__file__).resolve().parents[3])
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from neo.core import org_config, password_reset, passwords  # noqa: E402
from neo.core.removed_members import MemberRemoved  # noqa: E402
from neo.core.deleted_accounts import AccountDeleted  # noqa: E402

router = APIRouter()
log = logging.getLogger("neo.web.password_auth")

_SUPER_ROLES = ("super_admin", "owner")
_ADMIN_ROLES = ("super_admin", "owner", "admin")


def _store(request: Request):
    return getattr(request.app.state, "store", None)


def password_enabled(store=None) -> bool:
    try:
        return bool(org_config.get("auth_password_enabled", db=store))
    except Exception:  # noqa: BLE001 — unreadable settings: no password surface
        return False


def _client_addr(request: Request) -> str:
    """The caller's address for rate limiting. Behind the local nginx the
    socket peer is loopback and the real client is in X-Real-IP; a forwarded
    header from a NON-loopback peer is attacker-controlled and ignored."""
    peer = request.client.host if request.client else ""
    if peer in ("127.0.0.1", "::1", "localhost"):
        fwd = (request.headers.get("x-real-ip")
               or (request.headers.get("x-forwarded-for") or "").split(",")[0]).strip()
        if fwd:
            return fwd
    return peer or "unknown"


def _role(request: Request, user: dict) -> str:
    email = (user.get("email") or "").strip().lower()
    role = (user.get("role") or "").lower()
    try:
        row = request.app.state.store.get_user(email)
        if row and row.get("role"):
            role = row["role"].lower()
        elif row is None:
            # The users row is gone (removed user). The
            # cookie outlives it by up to 14 days; its role must not.
            role = ""
    except Exception:  # noqa: BLE001
        pass
    return role


async def _body(request: Request) -> dict:
    ctype = (request.headers.get("content-type") or "").lower()
    try:
        if "application/json" in ctype:
            data = await request.json()
            return data if isinstance(data, dict) else {}
        form = await request.form()
        return {k: form.get(k) for k in form.keys()}
    except Exception:  # noqa: BLE001
        return {}


def mint_session(request: Request, email: str, provider: str) -> dict:
    """Same session shape the OAuth callback writes (+ roster entry)."""
    store = _store(request)
    name, user_id, role = email, None, None
    try:
        row = store.upsert_user(email, None, provider)
        name = row.get("name") or email.split("@")[0]
        user_id, role = row.get("id"), row.get("role")
    except MemberRemoved:
        raise   # removed between the password check and here: no session
    except AccountDeleted:
        raise   # deleted between the password check and here: no session
    except Exception:  # noqa: BLE001
        log.exception("password login upsert failed (session still set)")
    sess = {"email": email, "name": name, "provider": provider,
            "user_id": user_id, "role": role}
    request.session["user"] = sess
    try:
        roster = [a for a in (request.session.get("accounts") or [])
                  if isinstance(a, dict) and a.get("email")
                  and a["email"].lower() != email]
        roster.append(dict(sess))
        request.session["accounts"] = roster[-5:]
    except Exception:  # noqa: BLE001
        pass
    return sess


def _login_error(request: Request, wants_json: bool, msg: str, status: int,
                 email: str = "", retry_after: int = 0):
    headers = {"Retry-After": str(retry_after)} if retry_after else None
    if wants_json:
        return JSONResponse({"error": msg}, status_code=status, headers=headers)
    from .org_config import sign_in_methods
    from .auth import login_foot_domain, login_instance
    ctx = {"sign_in": sign_in_methods(_store(request)), "error": msg,
           "email": email, "foot_domain": login_foot_domain(),
           "instance": login_instance(request),
           "setup_open": False}
    ctx["google_configured"] = ctx["sign_in"]["google"]
    ctx["microsoft_configured"] = ctx["sign_in"]["microsoft"]
    return _templates(request).TemplateResponse(
        request, "login.html", ctx, status_code=status, headers=headers)


@router.post("/auth/password/login")
async def password_login(request: Request):
    store = _store(request)
    if not password_enabled(store):
        return HTMLResponse("Not found", status_code=404)
    wants_json = "application/json" in (request.headers.get("content-type") or "")
    data = await _body(request)
    email = str(data.get("email") or "").strip().lower()
    password = data.get("password")
    password = password if isinstance(password, str) else ""
    addr = _client_addr(request)
    keys_e, keys_a = passwords.login_key(email, addr), f"a:{addr}"

    if (passwords.EMAIL_LIMITER.blocked(keys_e)
            or passwords.ADDR_LIMITER.blocked(keys_a)):
        wait = max(passwords.EMAIL_LIMITER.retry_after(keys_e),
                   passwords.ADDR_LIMITER.retry_after(keys_a))
        log.warning("password_login rate_limited email=%s", email)
        return _login_error(request, wants_json,
                            "Too many attempts. Try again later.", 429,
                            email, wait)

    if not email or not password or not passwords.verify(email, password, db=store):
        passwords.EMAIL_LIMITER.fail(keys_e)
        passwords.ADDR_LIMITER.fail(keys_a)
        log.info("password_login denied email=%s", email)
        # One message for unknown email and wrong password (no enumeration).
        return _login_error(request, wants_json,
                            "That email and password don't match.", 401, email)

    passwords.EMAIL_LIMITER.clear(keys_e)
    try:
        sess = mint_session(request, email, "password")
    except AccountDeleted:
        return _login_error(request, wants_json,
                            "That email and password don't match.", 401, email)
    change = passwords.must_change(email, db=store)
    if change:
        request.session["must_change_password"] = True
    log.info("password_login ok email=%s", email)
    nxt = (safe_next(str(data.get("next") or ""))
           or safe_next(request.session.pop("post_login_next", None)) or "/app/")
    if wants_json:
        return {"ok": True, "user": {"email": sess["email"], "role": sess["role"]},
                "must_change_password": change, "next": nxt}
    return RedirectResponse(nxt, status_code=303)


@router.post("/api/me/password")
async def change_own_password(request: Request):
    store = _store(request)
    if not password_enabled(store):
        return JSONResponse({"error": "password_sign_in_disabled"}, status_code=404)
    user = _user_from_session(request)
    if not user:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    email = (user.get("email") or "").strip().lower()
    data = await _body(request)
    new = data.get("new") if isinstance(data.get("new"), str) else ""
    current = data.get("current") if isinstance(data.get("current"), str) else ""
    # Someone who already HAS a password must prove it (a stolen session must
    # not be able to take the account over); a first password set after an
    # SSO sign-in needs no current one.
    if passwords.has_password(email, db=store):
        key = f"e:{email}"
        if passwords.EMAIL_LIMITER.blocked(key):
            return JSONResponse({"error": "rate_limited"}, status_code=429)
        if not passwords.verify(email, current, db=store):
            passwords.EMAIL_LIMITER.fail(key)
            return JSONResponse({"error": "current_password_wrong"}, status_code=403)
    try:
        passwords.set_password(email, new, by=email, db=store)
    except passwords.PasswordError as e:
        return JSONResponse({"error": "invalid_password", "detail": str(e)},
                            status_code=400)
    request.session.pop("must_change_password", None)
    ended = _end_other_sessions(request, email)
    log.info("password changed by self email=%s", email)
    return {"ok": True, "other_sessions_ended": ended}


def _end_other_sessions(request: Request, email: str) -> bool:
    """A new password ends every web sign-in made before it, except the one
    in this browser when it is this person's own. Paired computers and phone
    numbers do not use the web session and are left alone."""
    from neo.core import web_sessions  # noqa: WPS433
    store = _store(request)
    user = _user_from_session(request) or {}
    try:
        who = web_sessions.addresses(store, email)
        web_sessions.end_everywhere(store, who)
    except Exception:  # noqa: BLE001 - the password itself did change
        log.exception("could not record the end of other sessions")
        return False
    if (user.get("email") or "").strip().lower() in who:
        keep_signed_in(request.session, who)
    _revoke_app_tokens(*who)
    return True


def _admin_target(request: Request, target: str):
    """(actor_email, target_email, None) or (.., .., error response)."""
    user = _user_from_session(request)
    if not user:
        return None, None, JSONResponse({"error": "unauthenticated"}, status_code=401)
    actor_role = _role(request, user)
    if actor_role not in _ADMIN_ROLES:
        return None, None, JSONResponse({"error": "admin_only"}, status_code=403)
    t = (target or "").strip().lower()
    row = None
    try:
        row = _store(request).get_user(t)
    except Exception:  # noqa: BLE001
        pass
    if not row:
        return None, None, JSONResponse({"error": "no_such_member"}, status_code=404)
    # An admin may not take over a super admin's account by resetting it.
    if (row.get("role") or "").lower() in _SUPER_ROLES and actor_role not in _SUPER_ROLES:
        return None, None, JSONResponse({"error": "super_admin_only"}, status_code=403)
    return (user.get("email") or "").strip().lower(), t, None


@router.post("/api/org/users/{email}/password")
async def admin_set_password(request: Request, email: str):
    store = _store(request)
    if not password_enabled(store):
        return JSONResponse({"error": "password_sign_in_disabled"}, status_code=404)
    actor, target, err = _admin_target(request, email)
    if err:
        return err
    data = await _body(request)
    supplied = data.get("password") if isinstance(data.get("password"), str) else ""
    temp = supplied or passwords.generate_password()
    try:
        # A password chosen by someone else is always temporary.
        passwords.set_password(target, temp, by=actor,
                               must_change=(target != actor), db=store)
    except passwords.PasswordError as e:
        return JSONResponse({"error": "invalid_password", "detail": str(e)},
                            status_code=400)
    passwords.clear_login_lock(target)
    log.info("password %s for %s by %s", "set" if supplied else "reset", target, actor)
    out = {"ok": True, "email": target, "must_change": target != actor,
           "other_sessions_ended": _end_other_sessions(request, target)}
    if not supplied:
        out["temporary_password"] = temp  # shown ONCE to the admin, never stored
    return out


@router.delete("/api/org/users/{email}/password")
def admin_clear_password(request: Request, email: str):
    store = _store(request)
    actor, target, err = _admin_target(request, email)
    if err:
        return err
    removed = passwords.clear_password(target, db=store)
    log.info("password cleared for %s by %s", target, actor)
    ended = _end_other_sessions(request, target) if removed else False
    return {"ok": True, "removed": removed, "other_sessions_ended": ended}


# ---------------------------------------------------------------------------
# Forgot password / reset. Nothing below logs a token, a link or
# a clear address: addresses are masked, tokens never reach a log line.

# "Forgot?" requests: per address 10 / 15 min (a visible 429, which says
# nothing about any account), per email 3 / 15 min (dropped SILENTLY, the
# reply is the same neutral one, so the limit cannot be used to probe).
FORGOT_ADDR_LIMITER = passwords.RateLimiter(limit=10, window=15 * 60)
FORGOT_EMAIL_LIMITER = passwords.RateLimiter(limit=3, window=15 * 60)
# Bad reset tokens per address: 10 / 15 min, then 429 (no token grinding).
RESET_ADDR_LIMITER = passwords.RateLimiter(limit=10, window=15 * 60)

_NEUTRAL = "If that email has a Neo account, we sent a reset link."
_PAGE_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def _mask(email: str) -> str:
    from neo.core import setup_code
    return setup_code.mask_email(email) or "-"


def _send_reset(email: str, db) -> None:
    """Background (after the neutral reply is on the wire, so a member and a
    stranger cost the same): mint + mail, only for an eligible member."""
    try:
        raw = password_reset.mint(email, db=db)
        if raw is None:
            return
        base = password_reset.public_base(db=db)
        if not base:
            log.warning("password reset: no public URL configured; use "
                        "`neo-setup reset-password` on the server")
            return
        how = password_reset.deliver(email, "reset",
                                     password_reset.link_for(base, raw))
        log.info("password reset link sent to %s via %s", _mask(email), how)
    except Exception as e:  # noqa: BLE001
        log.warning("password reset mail to %s failed (%s)", _mask(email),
                    getattr(e, "code", type(e).__name__))


def _send_changed(email: str) -> None:
    try:
        how = password_reset.deliver(email, "changed")
        log.info("password changed notice sent to %s via %s", _mask(email), how)
    except Exception as e:  # noqa: BLE001
        log.warning("password changed notice to %s failed (%s)", _mask(email),
                    getattr(e, "code", type(e).__name__))


def _page(request: Request, name: str, ctx: dict, status: int = 200, headers=None):
    h = dict(_PAGE_HEADERS)
    h.update(headers or {})
    return _templates(request).TemplateResponse(request, name, ctx,
                                                status_code=status, headers=h)


@router.get("/forgot")
def forgot_page(request: Request):
    if not password_enabled(_store(request)):
        return HTMLResponse("Not found", status_code=404)
    return _page(request, "forgot.html", {"sent": False, "error": None})


@router.post("/forgot")
async def forgot_submit(request: Request, background: BackgroundTasks):
    store = _store(request)
    if not password_enabled(store):
        return HTMLResponse("Not found", status_code=404)
    wants_json = "application/json" in (request.headers.get("content-type") or "")
    key_a = f"a:{_client_addr(request)}"
    if FORGOT_ADDR_LIMITER.blocked(key_a):
        wait = FORGOT_ADDR_LIMITER.retry_after(key_a)
        if wants_json:
            return JSONResponse({"error": "rate_limited"}, status_code=429,
                                headers={"Retry-After": str(wait)})
        return _page(request, "forgot.html",
                     {"sent": False, "error": "Too many requests. Try again later."},
                     429, {"Retry-After": str(wait)})
    FORGOT_ADDR_LIMITER.fail(key_a)
    data = await _body(request)
    email = str(data.get("email") or "").strip().lower()[:320]
    key_e = f"e:{email}"
    if email and "@" in email and not FORGOT_EMAIL_LIMITER.blocked(key_e):
        FORGOT_EMAIL_LIMITER.fail(key_e)
        background.add_task(_send_reset, email, store)
    if wants_json:
        return JSONResponse({"ok": True, "message": _NEUTRAL},
                            background=background, headers=_PAGE_HEADERS)
    resp = _page(request, "forgot.html", {"sent": True, "error": None})
    resp.background = background
    return resp


def _reset_ctx(token: str, email: str, error=None) -> dict:
    return {"valid": bool(email), "token": token if email else "", "email": email,
            "error": error, "min_length": passwords.MIN_LENGTH,
            "max_length": passwords.MAX_LENGTH}


@router.get("/reset")
def reset_page(request: Request):
    store = _store(request)
    if not password_enabled(store):
        return HTMLResponse("Not found", status_code=404)
    token = request.query_params.get("token") or ""
    email = password_reset.lookup(token, db=store) or ""
    return _page(request, "reset.html", _reset_ctx(token, email),
                 200 if email else 400)


@router.post("/reset")
async def reset_submit(request: Request, background: BackgroundTasks):
    store = _store(request)
    if not password_enabled(store):
        return HTMLResponse("Not found", status_code=404)
    wants_json = "application/json" in (request.headers.get("content-type") or "")
    key_a = f"a:{_client_addr(request)}"
    if RESET_ADDR_LIMITER.blocked(key_a):
        wait = RESET_ADDR_LIMITER.retry_after(key_a)
        if wants_json:
            return JSONResponse({"error": "rate_limited"}, status_code=429,
                                headers={"Retry-After": str(wait)})
        return _page(request, "reset.html",
                     _reset_ctx("", "", "Too many attempts. Try again later."),
                     429, {"Retry-After": str(wait)})
    data = await _body(request)
    token = data.get("token") if isinstance(data.get("token"), str) else ""
    new = data.get("password") if isinstance(data.get("password"), str) else ""
    confirm = data.get("confirm") if isinstance(data.get("confirm"), str) else ""

    def _fail(code: str, msg: str, status: int, email: str = ""):
        if wants_json:
            return JSONResponse({"error": code, "detail": msg}, status_code=status,
                                headers=_PAGE_HEADERS)
        return _page(request, "reset.html", _reset_ctx(token, email, msg), status)

    email = password_reset.lookup(token, db=store)
    if not email:
        RESET_ADDR_LIMITER.fail(key_a)
        log.info("password reset refused: invalid or expired token")
        return _fail("invalid_token", "This reset link is invalid or has expired.", 400)
    if new != confirm:
        return _fail("mismatch", "The two passwords don't match.", 400, email)
    try:
        email = password_reset.consume(token, new, db=store)
    except passwords.PasswordError as e:
        return _fail("invalid_password", str(e).capitalize() + ".", 400, email)
    except password_reset.ResetError:
        RESET_ADDR_LIMITER.fail(key_a)
        return _fail("invalid_token", "This reset link is invalid or has expired.", 400)
    # The owner proved control of the mailbox: lift the sign-in lockout.
    passwords.clear_login_lock(email)
    FORGOT_EMAIL_LIMITER.clear(f"e:{email}")
    # Whoever was signed in with the old password is signed out. This browser
    # is not signed in by this: it goes to /login with the new password.
    request.session.pop("must_change_password", None)
    _end_other_sessions(request, email)
    background.add_task(_send_changed, email)
    log.info("password reset completed for %s", _mask(email))
    if wants_json:
        return JSONResponse({"ok": True, "next": "/login?reset=done"},
                            background=background, headers=_PAGE_HEADERS)
    return RedirectResponse("/login?reset=done", status_code=303,
                            background=background)


def register_router(app) -> None:
    app.include_router(router)
