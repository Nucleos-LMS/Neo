"""``/api/model-routes`` and ``/api/model-spend`` — which model each of
Neo's purposes runs on, and what every call cost (E4.1).

``GET  /api/model-routes``            every purpose with its effective model
                                       and WHY (route / env / default), plus
                                       the models a route may name;
``PUT  /api/model-routes/{purpose}``   pin (``{"model": id}``) or clear
                                       (``{"model": ""}``) — super admin;
``GET  /api/model-spend?days=7``       the ledger folded by engine / model /
                                       purpose — admin.

Reading the table is org-level ops data like the scheduled jobs; writing it
changes what every turn in the org runs on, hence the self-modification
gate. The spend summary is money, so it is admin-only like the Members
page rather than open to everyone.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .org import _require_admin
from .selfmod import _require_super_admin, _user_from_session

log = logging.getLogger("neo.web.model_routes")
router = APIRouter(prefix="/api")


def _base_store(request: Request):
    st = request.app.state.store
    return st._base if hasattr(st, "_base") else st


def _options(request: Request) -> list[dict]:
    """The models a route may name: the Claude catalogue plus every external
    model THIS requester has a key for (an external row nobody can run is a
    route whose every call fails)."""
    from neo.domain import model_routing as mr  # noqa: WPS433

    rows = mr.picker_options()
    try:
        from neo.core import providers  # noqa: WPS433

        rows.extend(providers.selectable_models(_user_from_session(request)))
    except Exception:  # noqa: BLE001 — a broken keyfile hides a row, never 500s the pane
        pass
    return rows


@router.get("/model-routes")
def api_model_routes(request: Request):
    if not _user_from_session(request):
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    try:
        from neo.domain import model_routing as mr  # noqa: WPS433

        store = _base_store(request)
        return JSONResponse({
            "purposes": mr.table(store),
            "options": _options(request),
            "enabled": mr.enabled(),
        })
    except Exception as e:  # noqa: BLE001 — the pane must render
        log.warning("model-routes: list failed", exc_info=True)
        return JSONResponse({"purposes": [], "options": [], "error": type(e).__name__},
                            status_code=502)


@router.put("/model-routes/{purpose}")
async def api_set_model_route(purpose: str, request: Request):
    email, err = _require_super_admin(request)
    if err is not None:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    model = str((body or {}).get("model") or "").strip()
    slug = purpose.strip()
    if not slug or len(slug) > 64 or not all(ch.isalnum() or ch == "_" for ch in slug):
        return JSONResponse({"error": "bad_purpose"}, status_code=400)
    if model and model not in {o["id"] for o in _options(request)}:
        # Only a listed id: a typo here would silently send every call of
        # this purpose to a 404 and look exactly like Neo being broken.
        return JSONResponse({"error": "unknown_model", "model": model}, status_code=400)
    from neo.domain import model_routing as mr  # noqa: WPS433

    store = _base_store(request)
    row = mr.set_route(store, slug, model, actor=email)
    log.info("model-routes: %s -> %s by %s", slug, model or "(cleared)", email)
    return JSONResponse({"ok": True, "purpose": row})


@router.get("/model-spend")
def api_model_spend(request: Request):
    _user, err = _require_admin(request)
    if err is not None:
        return err
    try:
        days = float(request.query_params.get("days") or 7)
    except ValueError:
        days = 7.0
    days = max(0.04, min(days, 365.0))
    try:
        from neo.domain import model_routing as mr  # noqa: WPS433

        return JSONResponse(mr.spend_summary(_base_store(request), days=days))
    except Exception as e:  # noqa: BLE001
        log.warning("model-spend: summary failed", exc_info=True)
        return JSONResponse({"error": type(e).__name__}, status_code=502)


def register_router(app) -> None:
    app.include_router(router)
