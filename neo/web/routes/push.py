"""Web Push router for Neo / the web app.

Ticket: best-effort browser push for new Neo replies.

This is the ``/api`` façade + send path for the Web Push pipeline. The
subscription STORAGE and the service-worker ``push`` handler already exist
(``storage.upsert_push_subscription`` + ``neo/web/static/sw.js``); this module
adds the two endpoints the React SPA talks to plus a ``notify_user`` helper the
turn-completion path calls when Neo posts a reply.

Graceful degradation is the whole design constraint:

* If ``pywebpush`` is NOT installed, or the VAPID keys are not configured in
  the environment, EVERY path here degrades to a no-op:
    - ``GET /api/push/pubkey`` returns ``{"enabled": false}``.
    - ``POST /api/push/subscribe`` still persists the subscription (harmless).
    - ``notify_user`` logs-and-returns without raising.
  Nothing here can 500 a request or break the API when the infra is absent.

Activation (when the infra IS wanted) — see this module's report:
    # pywebpush comes with the app (requirements.txt). Never add it to one
    # server by hand: the next rebuild of the environment drops it.
    # generate a VAPID keypair, then set in the environment:
    #   VAPID_PUBLIC_KEY   (base64url, uncompressed EC P-256 public key)
    #   VAPID_PRIVATE_KEY  (base64url / PEM private key pywebpush accepts)
    #   VAPID_SUBJECT      ("mailto:you@example.com")

The keys are read from the environment ONLY — never generated or committed
here (they are long-lived secrets, same discipline as the rest of Neo's
credentials).
"""
from __future__ import annotations

import json
import logging
import os
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from neo.core import net_reach


log = logging.getLogger("neo.web.push")
router = APIRouter(prefix="/api")


# ---------------------------------------------------------------------------
# VAPID config (env-only)
# ---------------------------------------------------------------------------


def _vapid_public_key() -> str | None:
    v = (os.environ.get("VAPID_PUBLIC_KEY") or "").strip()
    return v or None


def _vapid_private_key() -> str | None:
    v = (os.environ.get("VAPID_PRIVATE_KEY") or "").strip()
    return v or None


def _vapid_subject() -> str:
    explicit = (os.environ.get("VAPID_SUBJECT") or "").strip()
    if explicit:
        return explicit
    # The push service wants a contact: the instance's assistant mailbox,
    # else its public origin, else a neutral placeholder (RFC 8292 only
    # requires a mailto: or https: URL).
    try:
        from ..org_settings import assistant_mailbox, public_base_url
        box = assistant_mailbox()
        if box:
            return f"mailto:{box}"
        base = public_base_url()
        if base.startswith("https://"):
            return base
    except Exception:  # noqa: BLE001
        pass
    return "mailto:admin@localhost"




def valid_endpoint(url) -> bool:
    """A Web Push endpoint Neo will store and POST to.

    The browser hands us this URL and the server later POSTs to it, so an
    unchecked value is a blind SSRF: ``http://169.254.169.254/...`` or a
    loopback admin port. Require https on a public host: no literal private
    / loopback / link-local IP, no internal-only name, and every address a
    name resolves to must be global. A name that does not resolve here is
    allowed (the send simply fails), so offline test hosts still work.
    """
    import urllib.parse
    if not isinstance(url, str) or len(url) > 2048:
        return False
    try:
        p = urllib.parse.urlsplit(url)
        port = p.port
    except ValueError:
        return False
    host = (p.hostname or "").rstrip(".").lower()
    if p.scheme != "https" or not host or p.username or p.password:
        return False
    return net_reach.host_ok(host, port or 443, allow=())


def _pywebpush():
    """Import pywebpush lazily. Returns the callable, or None when the lib
    isn't installed — the send path treats None as "push disabled"."""
    try:
        from pywebpush import webpush  # type: ignore

        return webpush
    except Exception:
        return None


_said_missing = False


def _warn_if_missing() -> None:
    """Say once that push is off when somebody set it up. No keys means nobody
    asked for push, and that stays quiet."""
    global _said_missing
    if _said_missing or not (_vapid_public_key() and _vapid_private_key()):
        return
    _said_missing = True
    log.warning("browser notifications are OFF: the VAPID keys are set but the "
                "pywebpush package cannot be loaded")


def push_enabled() -> bool:
    """True only when BOTH the library is importable AND the VAPID keypair is
    configured. Any missing piece → disabled (no-op everywhere)."""
    if _pywebpush() is None:
        _warn_if_missing()
        return False
    return bool(_vapid_public_key() and _vapid_private_key())


# ---------------------------------------------------------------------------
# GET /api/push/pubkey
# ---------------------------------------------------------------------------


@router.get("/push/pubkey")
def push_pubkey(request: Request):
    """Return the VAPID public key the browser needs to subscribe.

    ``{"enabled": true, "publicKey": "..."}`` when push is fully configured,
    else ``{"enabled": false}`` so the SPA can hide the "turn on notifications"
    affordance instead of attempting a doomed subscribe.
    """
    if not push_enabled():
        return JSONResponse({"enabled": False})
    return JSONResponse({"enabled": True, "publicKey": _vapid_public_key()})


# ---------------------------------------------------------------------------
# POST /api/push/subscribe
# ---------------------------------------------------------------------------


@router.post("/push/subscribe")
async def push_subscribe(request: Request):
    """Persist a W3C PushSubscription for the signed-in user.

    Body shape (browser ``PushSubscription.toJSON()``)::

        {"endpoint": "...", "keys": {"p256dh": "...", "auth": "..."}}

    Auth mirrors the rest of ``/api``: unauthenticated → 401 JSON (never a
    redirect). Persisting a subscription is harmless even when push is
    otherwise disabled, so we do NOT gate on ``push_enabled()`` here.
    """
    user = request.session.get("user")
    if not user:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)

    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=400)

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
    if not valid_endpoint(endpoint):
        return JSONResponse({"error": "invalid_endpoint"}, status_code=400)

    store = request.app.state.store
    store.upsert_push_subscription(
        user_email=(user.get("email") or "").strip().lower(),
        endpoint=endpoint,
        p256dh=p256dh,
        auth=auth,
        ua=ua,
        now=int(time.time()),
    )
    log.info("push subscribe user=%s endpoint=%s…",
             user.get("email"), str(endpoint)[:48])
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------------------
# POST /api/push/test — the setup card's "Send test notification"
# ---------------------------------------------------------------------------

# Per-user floor between test pushes. The button is a diagnostic, not a
# channel: a stuck click handler must not become a notification storm.
TEST_PUSH_MIN_INTERVAL_SECS = 10
_last_test_push: dict[str, float] = {}


@router.post("/push/test")
def push_test(request: Request):
    """Send ONE test notification to the signed-in user's own subscriptions.

    Why it exists: on macOS, Chrome can report Notification.permission ==
    "granted" while System Settings → Notifications has Chrome switched off,
    so the browser API alone cannot tell the user whether a push will show.
    The only honest check is to send one. Session-authed; the target is the
    session's own email — there is no recipient parameter to abuse.
    """
    user = request.session.get("user")
    email = ((user or {}).get("email") or "").strip().lower()
    if not email:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    if not push_enabled():
        return JSONResponse({"ok": False, "enabled": False, "sent": 0})
    now = time.time()
    if now - _last_test_push.get(email, 0.0) < TEST_PUSH_MIN_INTERVAL_SECS:
        return JSONResponse({"ok": False, "error": "too_soon"}, status_code=429)
    _last_test_push[email] = now
    sent = notify_user(
        request.app.state.store, email, "Neo test notification",
        "If you can see this, notifications from Neo reach you.", url="/app/",
    )
    return JSONResponse({"ok": sent > 0, "enabled": True, "sent": sent})


# ---------------------------------------------------------------------------
# notify_user — called from the turn-completion path (best-effort)
# ---------------------------------------------------------------------------


def notify_user(store, owner_email: str | None, title: str, body: str,
                url: str = "/") -> int:
    """Send a Web Push notification to every subscription owned by
    ``owner_email``. Best-effort: returns the number of pushes that were
    accepted by the push service (0 when disabled / no subs / all failed).

    NEVER raises — the caller wraps this in try/except too, but this function
    is itself defensive so a push failure can never affect the reply pipeline.
    Stale subscriptions (410 Gone / 404) are pruned as a side effect.
    """
    if not owner_email:
        return 0
    webpush = _pywebpush()
    priv = _vapid_private_key()
    if webpush is None or not priv:
        # Expected until VAPID keys are provisioned; keys without the package
        # are a fault, and logged once.
        if webpush is None:
            _warn_if_missing()
        log.debug("notify_user skipped (push disabled) owner=%s title=%r",
                  owner_email, title)
        return 0

    try:
        subs = store.list_push_subscriptions_for_user(
            owner_email.strip().lower()
        )
    except Exception as e:  # noqa: BLE001
        log.warning("notify_user: list subs failed owner=%s err=%s",
                    owner_email, e)
        return 0
    if not subs:
        return 0

    payload = json.dumps({"title": title, "body": body, "url": url})
    claims = {"sub": _vapid_subject()}
    sent = 0
    for sub in subs:
        if not valid_endpoint(sub["endpoint"]):
            # Stored before validation existed, or a name that now resolves
            # inward: never POST to it.
            log.warning("notify_user: skipped non-public endpoint owner=%s",
                        owner_email)
            continue
        info = {
            "endpoint": sub["endpoint"],
            "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
        }
        try:
            webpush(
                subscription_info=info,
                data=payload,
                vapid_private_key=priv,
                vapid_claims=dict(claims),
                # The address is a member's browser's word: judged where it connects,
                # and again on a redirect.
                requests_session=net_reach.requests_session(allow=()),
                timeout=20,
            )
            sent += 1
        except Exception as e:  # noqa: BLE001
            # 410 Gone / 404 → the browser dropped the subscription; prune it.
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status in (404, 410):
                try:
                    store.delete_push_subscription(sub["endpoint"])
                except Exception:
                    pass
                log.info("notify_user: pruned dead sub owner=%s status=%s",
                         owner_email, status)
            else:
                log.warning("notify_user: push failed owner=%s err=%s",
                            owner_email, e)
    return sent


# ---------------------------------------------------------------------------
# Wiring helper — invoked from neo.web.app.create_app()
# ---------------------------------------------------------------------------


def register_router(app) -> None:
    """Mount the push router on ``app`` (exposed as a callable to match the
    other the web app routers' registration shape)."""
    app.include_router(router)
