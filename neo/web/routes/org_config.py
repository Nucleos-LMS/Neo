"""Org settings API (``/api/org/config``) over ``neo.core.org_config``.

  * ``GET   /api/org/config``         super admin: every key + the registry
  * ``PATCH /api/org/config``         super admin: {key: value, ...}; every
                                      value is validated BEFORE any is written
                                      (a person only, never a running task)
  * ``GET   /api/org/config/public``  unauthenticated: the non-admin_only keys
                                      plus the EFFECTIVE sign-in methods — what
                                      the login page and the first-run wizard
                                      need before anyone is signed in.
  * ``GET   /api/org/config/ai-key``  super admin: is an org AI API key set,
                                      and where from (never the key)
  * ``PUT   /api/org/config/ai-key``  super admin, in person: add or replace it

Neo distribution contract decision 1: every per-org need is an org setting in
the DB, never env-per-customer and never a hardcoded email/domain/host.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .auth import _user_from_session

_REPO = str(Path(__file__).resolve().parents[3])
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from neo.core import org_config  # noqa: E402

router = APIRouter(prefix="/api/org/config")
log = logging.getLogger("neo.web.org_config")

_SUPER_ROLES = ("super_admin", "owner")


def _require_super(request: Request):
    """(user, None) for a super admin (DB role wins over the session's)."""
    user = _user_from_session(request)
    if not user:
        return None, JSONResponse({"error": "unauthenticated"}, status_code=401)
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
    except Exception:  # noqa: BLE001 — fall back to the session role
        pass
    if role not in _SUPER_ROLES:
        return None, JSONResponse({"error": "super_admin_only"}, status_code=403)
    return user, None


def _store(request: Request):
    return getattr(request.app.state, "store", None)


def sign_in_methods(store=None) -> dict:
    """EFFECTIVE sign-in methods: the org toggle AND a configured client.

    ``auth_google_enabled`` / ``auth_microsoft_enabled`` are tri-state: None
    (unset) follows configuration, so an install that had a Google client
    before org_kv existed keeps its button; False hides it even when a client
    is configured; True shows it only when the client really is configured
    (a button that 400s is worse than none)."""
    try:
        from neo.web.auth import provider_configured
    except Exception:  # pragma: no cover — imported as a top-level package
        from ..auth import provider_configured  # type: ignore
    out = {"password": bool(org_config.get("auth_password_enabled", db=store))}
    for prov in ("google", "microsoft"):
        flag = org_config.get(f"auth_{prov}_enabled", db=store)
        configured = provider_configured(prov)
        out[prov] = bool(configured and (flag is None or flag))
    return out


@router.get("")
def get_config(request: Request):
    _user, err = _require_super(request)
    if err:
        return err
    store = _store(request)
    return {
        "values": org_config.all(db=store),
        "registry": org_config.describe(),
        "install_kind": org_config.install_kind(db=store),
        # Keys whose default depends on the install: what is in force now.
        "effective": org_config.safe_defaults(db=store),
        "sign_in_methods": sign_in_methods(store),
    }


@router.get("/ai-key")
def get_ai_key(request: Request):
    _user, err = _require_super(request)
    if err:
        return err
    from neo.core import spawn_options
    source = spawn_options.org_api_key_source()
    return {"configured": bool(source), "source": source}


@router.put("/ai-key")
async def put_ai_key(request: Request):
    """Add or replace the org AI API key: the card first-run setup writes.
    Write-only. Who pays for a call is still decided by the router alone, so
    ``ai_billing_policy`` and seat-first are untouched by this."""
    user, err = _require_super(request)
    if err:
        return err
    from .vault import _is_turn
    if _is_turn(request):  # an agent must not change who the org pays through
        return JSONResponse({"error": "human_only",
                             "detail": "Only a signed-in person can change this key."},
                            status_code=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    raw = body.get("api_key") if isinstance(body, dict) else None
    key = raw.strip() if isinstance(raw, str) else ""
    from neo.core import spawn_options
    bad = spawn_options.org_api_key_problem(key)
    if bad:
        return JSONResponse({"error": "invalid", "detail": bad}, status_code=400)
    if spawn_options.org_api_key_source() == "server":
        # The service env wins over the card: saving here would look like it
        # worked and change nothing.
        return JSONResponse(
            {"error": "set_on_server",
             "detail": "This server's key is set in its environment file, which wins over "
                       "a key saved here. Change it there, or remove it there first."},
            status_code=409)
    try:
        spawn_options.store_org_api_key(key)
    except Exception as e:  # noqa: BLE001 -- the type only: a message could carry the value
        log.error("org AI key write failed: %s", type(e).__name__)
        return JSONResponse({"error": "store_failed",
                             "detail": "The key could not be saved on this server."},
                            status_code=500)
    log.info("org AI key replaced by %s", user.get("email"))
    source = spawn_options.org_api_key_source()
    return {"ok": True, "configured": bool(source), "source": source}


@router.patch("")
async def patch_config(request: Request):
    user, err = _require_super(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict) or not body:
        return JSONResponse({"error": "expected an object of {key: value}"},
                            status_code=400)
    unknown = [k for k in body if k not in org_config.REGISTRY]
    if unknown:
        return JSONResponse({"error": "unknown_keys", "keys": unknown},
                            status_code=400)
    store = _store(request)
    by = (user.get("email") or "").strip().lower()
    # Self-modification can only be switched on by a super admin, which the
    # gate above already is — but it is the one setting that widens what a
    # turn may do to the instance itself, so it is logged on its own line.
    try:
        written = org_config.set_many(body, by=by, db=store)
    except org_config.OrgConfigError as e:
        return JSONResponse({"error": "invalid_value", "detail": str(e)},
                            status_code=400)
    for k, v in written.items():
        log.info("org_config %s=%r by %s", k, v, by)
    return {"ok": True, "written": written, "values": org_config.all(db=store),
            "effective": org_config.safe_defaults(db=store)}


@router.get("/public")
def get_public_config(request: Request):
    store = _store(request)
    vals = org_config.all(db=store, include_admin_only=False)
    vals["sign_in_methods"] = sign_in_methods(store)
    # Whether /setup is still open (no admin yet) — the SPA routes on it.
    try:
        from .first_run import setup_open
        vals["setup_open"] = setup_open(store)
    except Exception:  # noqa: BLE001
        vals["setup_open"] = False
    return vals


def register_router(app) -> None:
    app.include_router(router)
