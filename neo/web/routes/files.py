"""Unified /files view (vulcan-echo-object-architecture).

Neo OWNS files. Source backends — Drive, SharePoint, OneDrive, Notion —
are plumbing. This route fans out to each, fold the results into a single
list with source chips, and renders ``files.html``.
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse

from ..neo_aggregator import FILE_SOURCES, unified_files


router = APIRouter()


def _wants_json(request: Request) -> bool:
    return request.headers.get("accept", "").startswith("application/json")


@router.get("/files")
async def files_view(request: Request):
    user = request.session.get("user")
    if not user:
        if _wants_json(request):
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        return RedirectResponse("/login", status_code=302)

    # LEGACY UI RETIRED. The React app is the ONLY human surface; a second
    # server-rendered implementation of the same screen is how the two drift
    # and how a Connect button ejected people into a different-looking page.
    # JSON callers (tests, native clients) still get JSON from this route —
    # only browsers are redirected.
    if not _wants_json(request):
        return RedirectResponse("/app/files", status_code=302)

    # Scope the fan-out to the caller. unified_files() with no factories uses
    # the SHARED (primary user's) Graph/Drive tokens, so listings must be
    # scoped to the caller's own connections. Non-primary callers take the
    # same hardened path as /api/files (their OWN M365 connection, or an empty
    # list with a connect nudge); only the primary / flag-off case keeps the
    # direct shared-token fan-out below.
    from .api import _scope, api_files
    scope = await asyncio.to_thread(_scope, request)
    if scope is not None:
        # Every signed-in caller, the primary included, gets THEIR OWN files.
        # api_files is a plain function (credentials in state.db + network
        # fan-out): called from this async route it must hop to the pool too,
        # or it runs the whole fan-out on the event loop.
        return await asyncio.to_thread(api_files, request)

    source_chip = (request.query_params.get("source") or "all").lower()
    if source_chip == "all" or source_chip not in FILE_SOURCES:
        wanted = FILE_SOURCES
    else:
        wanted = (source_chip,)

    # unified_files fans out to Drive/SharePoint/OneDrive over the network
    # (blocking urllib) — offload off the event loop and bound it so a slow
    # backend can't freeze the server. Degrades to an empty list with an error.
    try:
        payload = await asyncio.wait_for(
            asyncio.to_thread(unified_files, sources=wanted),
            timeout=20,
        )
    except (asyncio.TimeoutError, Exception):  # noqa: BLE001
        payload = {"rows": [], "errors": {"files": "timed out gathering files"}}

    if _wants_json(request):
        return JSONResponse({
            "files": payload["rows"],
            "errors": payload["errors"],
            "source": source_chip,
        })

    templates = request.app.state.templates
    return templates.TemplateResponse(
        request,
        "files.html",
        {
            "user": user,
            "files": payload["rows"],
            "errors": payload["errors"],
            "source_chip": source_chip,
            "sources": ("all",) + FILE_SOURCES,
        },
    )


def register_router(app) -> None:
    """Mount this router. Exposed as a callable so test_wiring.py can pin
    the create_app -> module edge with its spy mechanism."""
    app.include_router(router)
