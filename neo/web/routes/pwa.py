"""PWA endpoints for Neo / the web app.

Ticket: vulcan-cross-platform-pwa-then-native (Phase 2). Adds the three
pieces a service worker + push pipeline needs but which can't live under
``/static`` because of how browsers scope service workers:

* ``GET /sw.js`` — served from the root so the SW's default scope is the
  whole origin. A service worker only controls pages within or below the
  URL it was fetched from; if we mounted it as a static file at
  ``/static/sw.js`` it would only see ``/static/*`` pages, which defeats
  the entire offline-shell story. Hence a dedicated route that reads the
  bundled JS file off disk and returns it with the right MIME type +
  ``Service-Worker-Allowed: /`` header.
* ``GET /offline`` — the fallback page the service worker hands back to
  the browser when a network fetch fails. Rendered server-side so the
  shell shares the same brand + topbar as the rest of Neo.
* ``POST /push/subscribe`` — JSON-body endpoint (per Phase 1 hygiene #2)
  that persists a Web Push subscription against the signed-in user.
  ``DELETE /push/subscribe`` removes one by endpoint.

JSON-first: every route here returns JSON when the caller asks for it,
matching the pattern the ticket pins for "new routes added by the
in-progress tickets" (acceptance #1). HTML is opt-in via Accept header.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

import urllib.parse

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response


log = logging.getLogger("neo.web.pwa")
router = APIRouter()


# ---------------------------------------------------------------------------
# GET /mail/{email_key} — open an email in Neo's app, not OWA
# ---------------------------------------------------------------------------
@router.get("/mail/{email_key:path}")
def open_mail_in_echo(email_key: str, request: Request):
    """Open an email inside Neo's own app instead of the OWA web view.

    Neo's email links used to point at the Graph webLink (OWA — the "weird web
    Outlook"). An email thread is deterministically a Neo task
    (thread_ts = 'email-{conversationId}'), so map the email's conversation/
    message id to that task and redirect into the React app. Falls back to the
    app home if no task exists yet — never back to OWA."""
    store = getattr(request.app.state, "store", None)
    key = urllib.parse.unquote(email_key or "")
    task = None
    if store and key:
        try:
            task = store.get_task_by_thread_ts(f"email-{key}")
        except Exception:  # noqa: BLE001
            task = None
    if task and task.get("task_number"):
        return RedirectResponse(url=f"/app/tasks/{task['task_number']}", status_code=302)
    return RedirectResponse(url="/app", status_code=302)


HERE = Path(__file__).resolve().parent
from neo.core.paths import static_dir as _static_dir  # noqa: E402
STATIC_DIR = _static_dir()


def _wants_json(request: Request) -> bool:
    """Return True if the caller's Accept header asks for JSON.

    The ticket's pattern (acceptance #1) is ``startswith("application/json")``
    which is wider than strict negotiation — good enough for "native client
    asked for JSON vs browser asked for HTML". Empty / missing Accept
    defaults to HTML, matching FastAPI's existing template-route behavior.
    """
    accept = request.headers.get("accept", "")
    return accept.startswith("application/json")


# ---------------------------------------------------------------------------
# GET /sw.js
# ---------------------------------------------------------------------------
#
# The SW source lives at neo/web/static/sw.js so it sits next to the other
# client-side bundles and tests can read it directly. A copy published into
# the runtime static dir wins, the same order the /static mount uses. The
# HTTP endpoint reads + re-serves it with the headers the browser needs.

_SW_PATH = STATIC_DIR / "sw.js"


def _sw_path():
    from ..static_files import find_static
    return find_static("sw.js") or _SW_PATH


@router.get("/sw.js")
def service_worker():
    sw = _sw_path()
    if not sw.is_file():
        # Same fail-fast posture the integrations router uses: a missing
        # static asset is a deploy problem, not a runtime one. Caller
        # gets a clear 404 instead of a half-broken SW registration.
        return Response("Service worker bundle missing", status_code=404)
    body = sw.read_bytes()
    return Response(
        content=body,
        media_type="application/javascript",
        headers={
            # ``Service-Worker-Allowed: /`` lets a SW fetched from any path
            # claim the whole-origin scope. We're already serving from /
            # so this is redundant — but pin it so a future move to
            # /static/sw.js wouldn't silently lose scope.
            "Service-Worker-Allowed": "/",
            # Service workers ignore HTTP cache rules for the SW script
            # itself only up to 24h; explicit no-cache makes redeploys
            # land instantly.
            "Cache-Control": "no-cache, no-store, must-revalidate",
        },
    )


# ---------------------------------------------------------------------------
# GET /offline
# ---------------------------------------------------------------------------


@router.get("/offline")
def offline(request: Request):
    """Static fallback page the service worker shows when the user is
    offline AND the requested HTML page wasn't cached. Engagement-neutral
    — the owner sees the brand + "you're offline" + a manual retry button."""
    if _wants_json(request):
        return JSONResponse({"status": "offline"})
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request, "offline.html", {"user": request.session.get("user")},
    )


# ---------------------------------------------------------------------------
# POST /push/subscribe   +   DELETE /push/subscribe
# ---------------------------------------------------------------------------


def _store(request: Request):
    """Late-bound store getter — tests monkeypatch ``app.state.store``
    after construction, so a per-request lookup keeps the indirection."""
    return request.app.state.store


@router.post("/push/subscribe")
async def push_subscribe(request: Request):
    """Persist a Web Push subscription for the signed-in user.

    Body shape (the W3C PushSubscription JSON serialization)::

        {
          "endpoint": "https://fcm.googleapis.com/...",
          "keys": {"p256dh": "...", "auth": "..."}
        }

    A second pair of optional top-level keys is accepted for native
    clients that don't go through the browser:

        {"endpoint": "...", "p256dh": "...", "auth": "...", "ua": "..."}

    Auth: the same allowlist-session gate the rest of Neo uses. An
    unauthenticated POST returns 401 (not 302 to /login) so native
    clients fail fast instead of silently following a redirect into HTML.
    """
    user = request.session.get("user")
    if not user:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)

    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(
            {"error": "invalid_json"}, status_code=400,
        )
    if not isinstance(payload, dict):
        return JSONResponse(
            {"error": "invalid_json"}, status_code=400,
        )

    endpoint = payload.get("endpoint")
    keys = payload.get("keys") or {}
    p256dh = payload.get("p256dh") or keys.get("p256dh")
    auth = payload.get("auth") or keys.get("auth")
    ua = payload.get("ua") or request.headers.get("user-agent")

    if not (endpoint and p256dh and auth):
        return JSONResponse(
            {"error": "missing_fields",
             "required": ["endpoint", "p256dh", "auth"]},
            status_code=400,
        )
    from .push import valid_endpoint
    if not valid_endpoint(endpoint):   # blind SSRF
        return JSONResponse({"error": "invalid_endpoint"}, status_code=400)

    store = _store(request)
    store.upsert_push_subscription(
        user_email=user.get("email"),
        endpoint=endpoint,
        p256dh=p256dh,
        auth=auth,
        ua=ua,
        now=int(time.time()),
    )
    log.info(
        "push_subscribe user=%s endpoint=%s…",
        user.get("email"), endpoint[:48],
    )
    return JSONResponse({"ok": True})


@router.delete("/push/subscribe")
async def push_unsubscribe(request: Request):
    """Remove a push subscription. Body: ``{"endpoint": "..."}``.

    Idempotent — deleting a non-existent endpoint returns ``{"ok": true,
    "deleted": 0}`` rather than 404, because the browser may already have
    discarded it client-side (which is exactly when we expect this call).
    """
    user = request.session.get("user")
    if not user:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    endpoint = (payload or {}).get("endpoint")
    if not endpoint:
        return JSONResponse(
            {"error": "missing_fields", "required": ["endpoint"]},
            status_code=400,
        )
    store = _store(request)
    deleted = store.delete_push_subscription(endpoint)
    return JSONResponse({"ok": True, "deleted": deleted})


# ---------------------------------------------------------------------------
# Wiring helper — invoked from neo.web.app.create_app()
# ---------------------------------------------------------------------------


def register_router(app) -> None:
    """Mount the PWA endpoints on ``app``.

    Exposed as a callable (rather than the bare ``router``) so
    ``neo/tests/test_wiring.py`` can spy the include via the same
    parametrized harness it uses for the integrations dashboard. The
    wiring matters because a silent revert of this include would leave
    ``/sw.js`` returning 404 — which would in turn leave every installed
    iPhone home-screen icon launching an inert page.
    """
    app.include_router(router)
