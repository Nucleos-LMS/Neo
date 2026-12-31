"""/api/handsfree/lease — ONE live hands-free session per account.

Only the thread that is open talks; once you navigate away, the old one stops.
With two copies of the app on one phone running hands-free at once, both would
read aloud, a barge would stop only one of them, and the older copy would keep
reading after the person moved to another thread. In-page teardown can't reach another copy of the
app (a second window, a Safari tab next to the installed app), so the server
holds the lease:

    POST /api/handsfree/lease  {instance, claim}
        claim=true  -> this copy takes the lease (a new session, or a voice
                       thread switch inside the same copy).
        claim=false -> heartbeat. {owner:false} = another copy took over:
                       the caller ends its session at once.

In memory: one process serves the app, and a restart dropping every lease is
safe — the first heartbeat after it re-adopts the free lease.
"""
from __future__ import annotations

import re
import threading
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .auth import _user_from_session

router = APIRouter(prefix="/api/handsfree")

_INSTANCE_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
# A copy that stopped heartbeating (closed, frozen in the background) for this
# long loses the lease to anyone — but never to itself silently.
STALE_SECS = 30

_lock = threading.Lock()
_leases: dict[str, tuple[str, float]] = {}


def lease(email: str, instance: str, claim: bool, now: float | None = None) -> bool:
    """True when `instance` holds `email`'s lease after this call."""
    now = time.time() if now is None else now
    with _lock:
        cur = _leases.get(email)
        # A claim always wins. A heartbeat keeps its own lease, or adopts a
        # free/stale one; it never steals back a lease another copy claimed.
        if claim or cur is None or cur[0] == instance or now - cur[1] > STALE_SECS:
            _leases[email] = (instance, now)
            return True
        return False


def release(email: str, instance: str) -> None:
    with _lock:
        cur = _leases.get(email)
        if cur and cur[0] == instance:
            _leases.pop(email, None)


def _reset() -> None:
    with _lock:
        _leases.clear()


@router.post("/lease")
async def handsfree_lease(request: Request):
    user = _user_from_session(request)
    email = ((user or {}).get("email") or "").strip().lower()
    if not email:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    inst = str(body.get("instance") or "")
    if not _INSTANCE_RE.match(inst):
        return JSONResponse({"error": "bad_instance"}, status_code=400)
    if body.get("release"):
        release(email, inst)
        return JSONResponse({"ok": True, "owner": False})
    return JSONResponse({"ok": True, "owner": lease(email, inst, bool(body.get("claim")))})


def register_router(app) -> None:
    app.include_router(router)
