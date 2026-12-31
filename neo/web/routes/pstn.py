"""PSTN inbound (``POST /api/pstn/inbound``) — phase 2 of one thread, many transports.

The phone's audio process (voice-pipecat) forwards
Twilio's voice webhook here VERBATIM — the URL Twilio signed, the form
params, the ``X-Twilio-Signature`` — and this route decides, in the brain's
own process, whether the call gets an account:

  1. LOOPBACK ONLY (the turn-token rule: 127.0.0.1/::1, no forwarded
     header). Anything that came through the proxy is a 404.
  2. The Twilio signature must validate against this instance's
     ``TWILIO_AUTH_TOKEN``. Unsigned or forged → refused. (The forwarder is
     not trusted to have checked it; Twilio's HMAC is the root of trust.)
  3. ``phone_auth.resolve_caller(From)`` — None for unknown, unverified,
     malformed, anonymous/withheld — → refused. NEVER a default user.
  4. A guest cannot start a conversation (same rule as +New / web calls).

Then the call is opened exactly as the web call opens one — the SAME
``create_web_task`` and ``store.start_web_call`` (transport ``pstn``) AS THE
CALLER — and the response carries a turn token for that task + caller, which
the audio process uses (over loopback) to post body-mode turns into the
ordinary ``/api/calls/{id}/turn``. See ``neo/channels/voice/pstn.py``.

Refusals come back as ``{ok: false, reason}`` with HTTP 200 so the forwarder
can speak the refusal; the reason is one of unsigned / unattested /
unverified / guest / ai_permission / bad_request. Idempotent on CallSid: Twilio retrying the webhook gets the same
call, not a second task.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import re
import time
from urllib.parse import urlparse

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter(prefix="/api/pstn")
log = logging.getLogger("neo.web.pstn")

_CALL_SID = re.compile(r"^CA[0-9a-fA-F]{32}$")


def _refuse(reason: str, **log_fields) -> JSONResponse:
    log.warning("pstn inbound REFUSED (%s) %s", reason,
                " ".join(f"{k}={v}" for k, v in log_fields.items()))
    return JSONResponse({"ok": False, "reason": reason})


def _twilio_signature(token: str, url: str, params) -> str:
    """Twilio's documented signature: HMAC-SHA1 over the URL followed by every
    parameter name and value, sorted, a repeated name's different values once
    each. ``params`` is a dict or a multi-value form (getall / getlist)."""
    getall = getattr(params, "getall", None) or getattr(params, "getlist", None)
    text = url
    for name in sorted(set(params)):
        for value in sorted(set(getall(name) if getall else [params[name]])):
            text += name + value
    return base64.b64encode(
        hmac.new(token.encode(), text.encode(), hashlib.sha1).digest()).decode()


def _port_variants(url: str) -> tuple[str, str]:
    """``url`` without and with its port: Twilio signs either form."""
    uri = urlparse(url)
    if uri.port:
        return uri._replace(netloc=uri.netloc.split(":")[0]).geturl(), uri.geturl()
    port = 443 if uri.scheme == "https" else 80
    return uri.geturl(), uri._replace(netloc=f"{uri.netloc}:{port}").geturl()


def _signature_ok(url: str, params: dict, signature: str) -> bool:
    """Same rules as the twilio package's RequestValidator, standard library
    only: that package is in the phone agent's environment, not the web app's,
    and importing it here refused every call."""
    token = (os.environ.get("TWILIO_AUTH_TOKEN") or "").strip()
    if not token or not signature or not url:
        return False
    try:
        given = signature.encode()
        matches = [hmac.compare_digest(_twilio_signature(token, u, params).encode(), given)
                   for u in _port_variants(url)]
    except Exception:  # noqa: BLE001 — cannot verify = refuse
        return False
    return any(matches)


def _stir_ok(params: dict, store=None) -> bool:
    """True unless the caller-ID check is on (org_config.caller_id_required)
    and the call's StirVerstat is not one of VOICE_STIR_LEVELS (default "A")."""
    from neo.core import org_config
    if not org_config.caller_id_required(db=store):
        return True
    levels = {x.strip().upper() for x in
              (os.environ.get("VOICE_STIR_LEVELS") or "A").split(",") if x.strip()}
    verstat = str(params.get("StirVerstat") or "").strip()
    if not verstat.startswith("TN-Validation-Passed-"):
        return False
    return verstat.rsplit("-", 1)[-1].upper() in levels


@router.post("/inbound")
async def pstn_inbound(request: Request):
    from ..turn_auth import is_loopback

    if not is_loopback(request.scope):
        return JSONResponse({"error": "not_found"}, status_code=404)
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("params"), dict):
        return _refuse("bad_request")
    url = str(data.get("url") or "")
    params = {str(k): str(v) for k, v in data["params"].items()}
    signature = str(data.get("signature") or "")
    call_sid = params.get("CallSid", "")

    if not _signature_ok(url, params, signature):
        return _refuse("unsigned", call_sid=call_sid[:12])
    if not _CALL_SID.match(call_sid):
        return _refuse("bad_request", call_sid=call_sid[:12])

    # A Twilio signature proves Twilio relayed the call, not who
    # is calling -- caller ID is spoofable. The carrier's STIR/SHAKEN verdict
    # is the one signal that it isn't. On for a new install; an older one keeps
    # its choice until a super admin turns it on in Settings.
    if not _stir_ok(params, request.app.state.store):
        return _refuse("unattested", call_sid=call_sid[:12])

    from neo.channels.voice import phone_auth

    email = phone_auth.resolve_caller(params.get("From"))
    if not email:
        return _refuse("unverified", call_sid=call_sid[:12])
    email = email.strip().lower()

    store = request.app.state.store
    user = store.get_user(email) or {}
    if not user:
        return _refuse("unverified", call_sid=call_sid[:12])
    if (user.get("role") or "").strip().lower() == "guest":
        return _refuse("guest", call_sid=call_sid[:12])

    # A call sends the caller's voice to one AI company and Neo's words to
    # another from the first second, so all of them need a yes beforehand.
    from neo.core import ai_consent
    if not all(ai_consent.allows(email, s, db=store)
               for s in (ai_consent.ANTHROPIC, *ai_consent.VOICE)):
        return _refuse("ai_permission", call_sid=call_sid[:12])

    from neo.core import turn_principal
    from neo.channels.voice.pstn import TOKEN_TTL_SECS

    call_id = f"pc-{call_sid}"
    call = store.get_web_call(call_id)
    if call and (call.get("owner_email") or "").strip().lower() != email:
        return _refuse("bad_request", call_sid=call_sid[:12])  # never re-own a call
    if not call:
        from .tasks import create_web_task

        now = int(time.time())
        task_number = create_web_task(store, email, origin="pstn")
        call = store.start_web_call(
            call_id=call_id, task_number=task_number, owner_email=email,
            transport="pstn", minted=True, now=now,
        )
    if call.get("ended_at") is not None:
        return _refuse("bad_request", call_sid=call_sid[:12])
    token = turn_principal.mint(int(call["task_number"]), email, ttl_secs=TOKEN_TTL_SECS,
                                call_id=call_id)
    log.info("pstn call %s opened for %s on task %s", call_id, email, call["task_number"])
    return JSONResponse({
        "ok": True,
        "call_id": call_id,
        "task_number": int(call["task_number"]),
        "token": token,
        "name": (user.get("name") or "").split(" ")[0],
    })


def register_router(app) -> None:
    app.include_router(router)
