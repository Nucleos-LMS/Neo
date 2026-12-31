"""iMessage bridge endpoints — the server side of the desktop app's relay.

The Neo desktop app on the owner's Mac (desktop/imessage.js) polls Messages.app's
chat.db and POSTs new rows to /api/desktop/imessage/inbound; it drains
outbound sends from /api/desktop/imessage/outbox and delivers them through
Messages.app via osascript. Auth is the same paired-device token the browser
bridge heartbeat uses (browser_session._secret_ok).

Routing policy:
  * Inbound texts are RECORDED ONLY (neo/domain/imessages.py) — no auto-task.
    Neo reads/searches them when asked ("what did Jordan text me?").
  * The SELF-CHAT (the owner texting their own handle = texting Neo) is the command
    channel: those messages become task turns exactly like a Slack DM, and
    Neo's reply mirrors back into the chat via the multi-channel bus
    (tasks.mirror_to_channels, kind="imessage").
  * Outbound to anyone else only ever enters the outbox through draft_send's
    approved "imessage" DRAFT_CARD — never directly from here.
"""
from __future__ import annotations

from neo.core.legacy_names import LEGACY_PRIMARY_AUTHOR
import logging
import time
import uuid

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from neo.domain import imessages

log = logging.getLogger("neo.web.imessage")
router = APIRouter()

THREAD_KIND = "imessage"


def _imessage_owner() -> str:
    """The account the iMessage channel belongs to. Self-chat turns run on an
    ownerless task, which the composer resolves to the PRIMARY user — so the
    only device allowed to feed (or drain) this channel is one the primary
    user paired. Resolved from org settings, never a literal."""
    from ..org_settings import primary_user_email

    return (primary_user_email() or "").strip().lower()


def _authed(payload: dict) -> bool:
    return _authed_device(payload) is not None


def _authed_device(payload: dict) -> dict | None:
    """The device identity behind ``payload``, or None (refused). Callers
    that scope a write to the device or its owner (contacts) use
    the identity; everything else uses ``_authed``.

    A paired device may use the iMessage relay ONLY when (a) its token
    verifies, (b) the device belongs to the iMessage owner, and (c) the owner
    has not turned Messages off for it. Every failure — including an
    exception anywhere in the check — is a refusal (
    any member could pair a desktop and post self-chat rows that ran as the
    primary user; the permission check used to fail OPEN)."""
    try:
        from .browser_session import _auth_device

        ident = _auth_device(str(payload.get("secret") or ""))
        if ident is None:
            return None
        owner = _imessage_owner()
        device_owner = str(ident.get("owner") or "").strip().lower()
        if not owner or device_owner != owner:
            log.warning(
                "imessage: refused device %s (not the iMessage owner's)",
                ident.get("device_id"),
            )
            return None
        # The owner can turn Messages off per device (Settings → My devices).
        from neo.core import device_control
        if not device_control.allowed(ident["device_id"], "imessage"):
            return None
        return ident
    except Exception:  # noqa: BLE001 — fail CLOSED
        log.warning("imessage auth check failed; refusing", exc_info=True)
        return None


def _dispatch_self_chat_turn(app, store, msg: dict) -> None:
    """A message the owner typed into his self-chat = an instruction to Neo.
    Bind it to the per-chat task thread and run the brain via the same
    composer path the web app uses; the reply fans back out to iMessage
    through the connected-channel bus."""
    text = (msg.get("body") or "").strip()
    chat_guid = (msg.get("chat_guid") or "").strip()
    if not text or not chat_guid:
        return
    thread_ts = f"imessage-{chat_guid}"
    now_ts = int(time.time())

    session_uuid, _ = store.get_or_create_session(
        thread_ts,
        channel_id="imessage",
        user_id=LEGACY_PRIMARY_AUTHOR,
        now=now_ts,
        default_session_uuid=str(uuid.uuid4()),
        thread_kind=THREAD_KIND,
    )
    task_number, _created = store.get_or_create_task(
        thread_ts=thread_ts,
        session_uuid=session_uuid,
        conversation_id=thread_ts,
        local_task_id=thread_ts,
        user_message=text[:500],
        now=now_ts,
        task_kind=THREAD_KIND,
    )
    try:
        store.connect_channel(
            thread_ts, "imessage",
            {"chat_guid": chat_guid, "handle": msg.get("handle") or ""},
            added_by=LEGACY_PRIMARY_AUTHOR, now=now_ts,
        )
        store.connect_channel(
            thread_ts, "web", {"task_number": task_number}, now=now_ts,
        )
    except Exception:  # noqa: BLE001 — bus registration is best-effort
        log.debug("imessage: connect_channel failed", exc_info=True)

    task = store.get_task(task_number)
    if not task:
        log.warning("imessage: task %s vanished after create", task_number)
        return
    from .tasks import _run_composer_message

    _run_composer_message(
        app=app, store=store, task=dict(task), body=text,
        source="imessage", origin="imessage",
    )
    log.info("imessage: self-chat turn dispatched task=%s", task_number)


@router.post("/api/desktop/imessage/inbound")
async def imessage_inbound(request: Request):
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "bad_json"}, status_code=400)
    # Everything below is SQLite (device auth, imessage.db, state.db task
    # writes) — run it in the threadpool, never on the event loop.
    return await run_in_threadpool(_inbound_sync, request, payload)


def _inbound_sync(request: Request, payload) -> JSONResponse:
    if not isinstance(payload, dict) or not _authed(payload):
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)

    msgs = payload.get("messages") or []
    if not isinstance(msgs, list):
        return JSONResponse({"ok": False, "error": "bad_messages"}, status_code=400)
    new = imessages.record_messages(msgs[:200])

    # Self-chat command turns. Guards against Neo's own sends echoing back:
    # the bridge tags rows it sent itself (echo_sent), and the outbox body
    # match catches anything the tag missed.
    dispatched = 0
    by_guid = {(m.get("guid") or ""): m for m in msgs if isinstance(m, dict)}
    store = request.app.state.store
    for row in new:
        raw = by_guid.get(row["guid"]) or {}
        if not (row["is_self_chat"] and row["is_from_me"]):
            continue
        if raw.get("echo_sent") or imessages.was_recently_sent(row["body"]):
            continue
        try:
            _dispatch_self_chat_turn(request.app, store, row)
            dispatched += 1
        except Exception:  # noqa: BLE001
            log.exception("imessage: self-chat dispatch failed guid=%s", row["guid"])

    return JSONResponse({"ok": True, "new": len(new), "dispatched": dispatched})


@router.post("/api/desktop/imessage/contacts")
async def imessage_contacts(request: Request):
    """Handle -> contact name pairs from the owner's Mac (desktop/
    imessage_contacts.js). Same device auth as /inbound; rows are
    scoped to the device's owner. Only names for handles in chat.db arrive."""
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "bad_json"}, status_code=400)
    return await run_in_threadpool(_contacts_sync, payload)


def _contacts_sync(payload) -> JSONResponse:
    ident = _authed_device(payload) if isinstance(payload, dict) else None
    if ident is None:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    contacts = payload.get("contacts")
    if not isinstance(contacts, list):
        return JSONResponse({"ok": False, "error": "bad_contacts"}, status_code=400)
    owner = str(ident.get("owner") or "").strip().lower()
    device = str(ident.get("device_id") or "")
    counts = imessages.upsert_contacts(
        owner, device, contacts, full=bool(payload.get("full")),
    )
    # Counts only: contact names are personal data and never hit the log.
    log.info("imessage: contacts from %s upserted=%d removed=%d",
             device, counts["upserted"], counts["removed"])
    return JSONResponse({"ok": True, **counts})


@router.post("/api/desktop/imessage/outbox")
async def imessage_outbox(request: Request):
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "bad_json"}, status_code=400)
    # The Mac bridge polls this every few seconds. pending_outbound was on the
    # loop sampler's hot list: SQLite on the event loop. All of
    # it (device auth, acks, the outbox read) runs in the threadpool now.
    return await run_in_threadpool(_outbox_sync, payload)


def _outbox_sync(payload) -> JSONResponse:
    if not isinstance(payload, dict) or not _authed(payload):
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)

    for ack in payload.get("ack") or []:
        try:
            imessages.mark_outbound(
                int(ack.get("id")), ok=bool(ack.get("ok")),
                error=str(ack.get("error") or ""),
            )
        except Exception:  # noqa: BLE001
            log.warning("imessage: bad ack %r", ack)

    pending = [
        {"id": r["id"], "chat_guid": r["chat_guid"], "handle": r["handle"],
         "body": r["body"]}
        for r in imessages.pending_outbound()
    ]
    return JSONResponse({"ok": True, "outbox": pending})


def register_router(app) -> None:
    app.include_router(router)
