"""App Store HTTP routes (releases, install pin, update, yank, review).

    GET  /api/app-store                            catalog: apps the caller can see with an installable release
    GET  /api/app-store/{slug}/releases            list (viewer must be able to see the app)
    POST /api/app-store/{slug}/releases            publish the app as it is (owner; access is read from it); runs the scan (default_checks) at once
    POST /api/app-store/{slug}/releases/{v}/yank   withdraw (owner)
    POST /api/app-store/{slug}/releases/{v}/review super admin approves a release that grew access
    POST /api/app-store/{slug}/install             pin a release (accept_permissions required)
    GET  /api/app-store/{slug}/update              opt-in: what an update would change
    POST /api/app-store/{slug}/update              apply it (accept_permissions when access grows)
    POST /api/app-store/{slug}/unpin               drop the caller's own pin: the app as it is now

The caller is always the signed-in session user; no email comes from the body.
Domain rules live in neo/domain/app_store.py. Nothing here lists across orgs.
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .auth import _user_from_session

router = APIRouter(prefix="/api/app-store")

_ERR = {PermissionError: 403, ValueError: 400, KeyError: 404}


def _who(request: Request):
    user = _user_from_session(request)
    email = ((user or {}).get("email") or "").strip().lower()
    if not email:
        return None, JSONResponse({"error": "unauthenticated"}, status_code=401)
    return email, None


def _mods():
    from neo.domain import app_store, org_apps
    return app_store, org_apps


def _fail(e: Exception):
    code = next((c for t, c in _ERR.items() if isinstance(e, t)), 500)
    return JSONResponse({"error": str(e.args[0]) if e.args else type(e).__name__}, status_code=code)


def _visible(slug: str, email: str):
    _, org_apps = _mods()
    if not org_apps.can_view(slug, email):
        return JSONResponse({"error": "not_found"}, status_code=404)
    return None


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
    except Exception:
        return {}
    return b if isinstance(b, dict) else {}


@router.get("")
def catalog(request: Request):
    email, err = _who(request)
    if err:
        return err
    s, _ = _mods()
    return {"apps": s.catalog(email)}


@router.get("/{slug}/releases")
def releases(slug: str, request: Request):
    email, err = _who(request)
    if err:
        return err
    if (r := _visible(slug, email)):
        return r
    s, _ = _mods()
    return {"releases": s.list_releases(slug)}


@router.post("/{slug}/releases")
async def publish(slug: str, request: Request):
    email, err = _who(request)
    if err:
        return err
    b = await _body(request)
    s, _ = _mods()
    try:
        version = str(b.get("version", ""))
        rel = s.publish_release(slug, version, str(b.get("commit_sha") or ""),
                                actor=email, notes=str(b.get("notes", "")))
        # Every release is scanned the moment it exists; nothing is installable
        # until this records a pass (a raising check records a FAIL).
        scan = s.scan_release(slug, version, s.default_checks())
        return {**rel, "scan": scan}
    except Exception as e:  # noqa: BLE001
        return _fail(e)


@router.post("/{slug}/releases/{version}/yank")
async def yank(slug: str, version: str, request: Request):
    email, err = _who(request)
    if err:
        return err
    b = await _body(request)
    s, _ = _mods()
    try:
        s.yank(slug, version, actor=email, reason=str(b.get("reason", "")))
        return {"ok": True}
    except Exception as e:  # noqa: BLE001
        return _fail(e)


@router.post("/{slug}/releases/{version}/review")
def review(slug: str, version: str, request: Request):
    email, err = _who(request)
    if err:
        return err
    s, _ = _mods()
    try:
        s.approve_review(slug, version, reviewer=email)
        return {"ok": True}
    except Exception as e:  # noqa: BLE001
        return _fail(e)


@router.post("/{slug}/install")
async def install(slug: str, request: Request):
    email, err = _who(request)
    if err:
        return err
    if (r := _visible(slug, email)):
        return r
    b = await _body(request)
    s, _ = _mods()
    try:
        return s.install(slug, email, b.get("version") or None,
                         accept_permissions=b.get("accept_permissions") is True)
    except Exception as e:  # noqa: BLE001
        return _fail(e)


@router.get("/{slug}/update")
def update_info(slug: str, request: Request):
    email, err = _who(request)
    if err:
        return err
    s, _ = _mods()
    return {"update": s.available_update(slug, email)}


@router.post("/{slug}/update")
async def update_apply(slug: str, request: Request):
    email, err = _who(request)
    if err:
        return err
    b = await _body(request)
    s, _ = _mods()
    try:
        return s.update_install(slug, email, accept_permissions=b.get("accept_permissions") is True)
    except Exception as e:  # noqa: BLE001
        return _fail(e)


@router.post("/{slug}/unpin")
def unpin(slug: str, request: Request):
    email, err = _who(request)
    if err:
        return err
    s, _ = _mods()
    try:
        s.unpin(slug, email)
        return {"ok": True}
    except Exception as e:  # noqa: BLE001
        return _fail(e)


def register_router(app) -> None:
    app.include_router(router)
