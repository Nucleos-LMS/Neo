"""Text Neo: Settings -> Phone -> Text messaging, and the inbound SMS webhook.

  GET  /api/sms/status    the setup state the Settings section renders
  POST /api/sms/turn-on   the one button (super admin; files the fee card)
  POST /api/sms/inbound   Twilio's webhook (public, behind nginx like voice;
                          the Twilio signature is the authentication)

An inbound text works like a phone call: the sender's number must be one a
Neo user VERIFIED (``phone_auth.resolve_caller``), and the text becomes a turn
in that person's own SMS thread. An unknown sender gets an empty TwiML answer
and no agent run. Neo's reply goes back by text only once the A2P campaign is
LIVE (before that a reply would fail with 30034 anyway); the reply is still in
the thread either way. The outbound leg is ``transmit.transmit_twilio_sms``,
armed by the texter's own verified identity (G4: one transmit path).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from .auth import _user_from_session

router = APIRouter(prefix="/api/sms")
log = logging.getLogger("neo.web.sms")

TWIML_EMPTY = '<?xml version="1.0" encoding="UTF-8"?><Response/>'
MAX_INBOUND_CHARS = 1600
MAX_REPLY_CHARS = 1400
REPLY_WAIT_SECS = 15 * 60
RELAY_FIRST_WAIT = 3.0
RELAY_POLL = 4.0
# Carrier keywords: Twilio's Messaging Service answers these itself
# (Advanced Opt-Out); they must never start an agent run.
OPT_KEYWORDS = {"stop", "stopall", "unsubscribe", "cancel", "end", "quit",
                "start", "unstop", "yes", "help", "info"}


def _ss():
    from neo.domain import sms_setup  # noqa: WPS433
    return sms_setup


def _twiml() -> Response:
    return Response(TWIML_EMPTY, media_type="application/xml")


def _err(e) -> JSONResponse:
    return JSONResponse({"ok": False, "error": e.code, "detail": str(e), **e.extra},
                        status_code=e.status)


def _base_store(store):
    return store._base if hasattr(store, "_base") else store  # noqa: SLF001


@router.get("/status")
def sms_status(request: Request):
    user = _user_from_session(request)
    if not user:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    from neo.domain import org_people  # noqa: WPS433
    email = (user.get("email") or "").strip().lower()
    out = _ss().status(email)
    out["can_manage"] = org_people.is_super_admin_email(email)
    return JSONResponse({"ok": True, **out})


@router.post("/turn-on")
async def sms_turn_on(request: Request):
    user = _user_from_session(request)
    if not user:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    if user.get("provider") == "turn-token":
        # The charge approval is a human's tap; a turn may not start it.
        return JSONResponse({"ok": False, "error": "human_only",
                             "detail": "Turning on texting is a tap in Settings."},
                            status_code=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    fields = body.get("fields") if isinstance(body, dict) else None
    email = (user.get("email") or "").strip().lower()
    store = _base_store(request.app.state.store)
    ss = _ss()
    try:
        out = await asyncio.to_thread(ss.turn_on, store, email,
                                      fields if isinstance(fields, dict) else None)
    except ss.SmsSetupError as e:
        return _err(e)
    return JSONResponse({"ok": True, **out, "can_manage": True})


def _strip_markers(text: str) -> str:
    lines = [ln for ln in (text or "").splitlines()
             if not re.match(r"^\s*\[[A-Z_]+[:\]]", ln)]
    out = "\n".join(lines).strip()
    out = re.sub(r"\*\*(.+?)\*\*", r"\1", out)
    out = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1 (\2)", out)
    return re.sub(r"\n{3,}", "\n\n", out)


def compose_reply(rows: list[dict], *, link: str = "") -> str:
    """Neo's visible reply rows -> one text. Drafts/cards stay in the app."""
    parts = [_strip_markers(r.get("body") or "") for r in rows
             if (r.get("author") or "").lower() == "echo"
             and (r.get("kind") or "") not in ("draft", "status", "progress")]
    text = "\n\n".join(p for p in parts if p)
    if not text:
        return ""
    if len(text) > MAX_REPLY_CHARS:
        text = text[:MAX_REPLY_CHARS].rsplit(" ", 1)[0] + " ..."
        if link:
            text += f"\nMore: {link}"
    return text


async def _relay_reply(app, task_number: int, after_id: int, email: str, to: str) -> None:
    """Wait for the turn to finish, then text Neo's reply back (live only)."""
    store = app.state.store
    deadline = time.monotonic() + REPLY_WAIT_SECS
    await asyncio.sleep(RELAY_FIRST_WAIT)
    while time.monotonic() < deadline:
        task = store.get_task(int(task_number)) or {}
        if (task.get("status") or "") != "pending":
            break
        await asyncio.sleep(RELAY_POLL)
    rows = [m for m in store.list_vulcan_messages(int(task_number), since_id=int(after_id))
            if int(m.get("id") or 0) > int(after_id)]
    from neo.core import org_config  # noqa: WPS433
    link = f"{org_config.public_base_url().rstrip('/')}/app/tasks/{task_number}"
    text = compose_reply(rows, link=link)
    if not text:
        return
    ss = _ss()
    if not ss.replies_enabled():
        log.info("sms: reply for task %s kept in-thread (campaign not live)", task_number)
        return
    sid, token = ss._creds()  # noqa: SLF001
    svc = ss.messaging_service_sid()
    if not (sid and token and svc):
        return
    from neo.core import transmit  # noqa: WPS433
    try:
        await asyncio.to_thread(
            transmit.transmit_twilio_sms, armed_by=email, to=to, body=text,
            account_sid=sid, auth_token=token, messaging_service_sid=svc,
            payload_ref=f"sms-reply:{task_number}:{after_id}", task_number=int(task_number))
    except Exception as e:  # noqa: BLE001
        log.warning("sms: reply send for task %s failed: %s", task_number, type(e).__name__)


@router.post("/inbound")
async def sms_inbound(request: Request):
    form = await request.form()
    params = {k: str(v) for k, v in form.items()}
    sig = request.headers.get("X-Twilio-Signature", "")
    ss = _ss()
    if not any(ss.signature_ok(u, params, sig) for u in ss.inbound_urls()):
        log.warning("sms inbound: bad or missing Twilio signature; refused")
        return Response("forbidden", status_code=403)

    msg_sid = params.get("MessageSid") or params.get("SmsSid") or ""
    sender = params.get("From") or ""
    body = (params.get("Body") or "").strip()[:MAX_INBOUND_CHARS]
    if not ss.claim_inbound(msg_sid, sender):
        return _twiml()  # a Twilio retry of a text we already took

    from neo.channels.voice import phone_auth  # noqa: WPS433
    email = phone_auth.resolve_caller(sender)
    if not email:
        log.warning("sms inbound: unverified sender; no agent run")
        return _twiml()
    if not body or body.lower() in OPT_KEYWORDS:
        return _twiml()

    store = request.app.state.store
    from .tasks import _run_composer_message, create_web_task  # noqa: WPS433
    tn = ss.thread_for(email)
    task = store.get_task(tn) if tn else None
    if not task:
        tn = create_web_task(store, email, origin="sms")
        task = store.get_task(tn)
    ss.remember_thread(email, tn)
    ids = _run_composer_message(app=request.app, store=store, task=task, body=body,
                                author=email, origin="sms", principal=email)
    ss.note_inbound(msg_sid, email, tn)
    after = int((ids or {}).get("user_message_id") or 0)
    asyncio.get_running_loop().create_task(
        _relay_reply(request.app, tn, after, email, phone_auth.normalize(sender) or sender))
    return _twiml()


def poll_sms_setup(app) -> str:
    return _ss().tick(_base_store(app.state.store))


def register_router(app) -> None:
    app.include_router(router)
