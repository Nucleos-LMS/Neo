"""POST /api/voice/events — the hands-free player's speech-loop events.

The SPA posts {event} when Neo starts speaking, stops speaking, or hears the
person start talking. Apps the person connected that subscribed to the event
(neo/domain/voice_hooks.py) run in the background; this answers 202 before
any of them start, so speech is never held up by an app.

Off unless the person turned ``voice_media_hooks`` on in Settings. Checked
here too, not only in the SPA, so an old client can't fire hooks for someone
who never opted in.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from neo.domain import voice_hooks

from .auth import _user_from_session

log = logging.getLogger("voice_events")
router = APIRouter(prefix="/api/voice")


def _enabled(request: Request, email: str) -> bool:
    try:
        store = request.app.state.store
        base = store._base if hasattr(store, "_base") else store
        return bool(base.get_user_settings(email).get(voice_hooks.SETTING))
    except Exception as e:  # noqa: BLE001 — fail closed: no setting, no hooks
        log.info("voice_events: settings read failed for %s: %s", email, e)
        return False


@router.post("/events")
async def voice_event(request: Request):
    user = _user_from_session(request)
    email = ((user or {}).get("email") or "").strip().lower()
    if not email:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    event = body.get("event") if isinstance(body, dict) else None
    if event not in voice_hooks.EVENTS:
        return JSONResponse({"error": "unknown_event",
                             "events": list(voice_hooks.EVENTS)}, status_code=400)
    if not _enabled(request, email):
        return JSONResponse({"ok": False, "error": "disabled", "queued": []},
                            status_code=409)
    try:
        queued = voice_hooks.dispatch(email, event)
    except Exception as e:  # noqa: BLE001 — a hook problem is never a 5xx
        log.warning("voice_events: dispatch failed for %s: %s", email, e)
        queued = []
    return JSONResponse({"ok": True, "queued": queued}, status_code=202)


def register_router(app) -> None:
    app.include_router(router)
