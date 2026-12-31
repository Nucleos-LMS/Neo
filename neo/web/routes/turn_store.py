"""Loopback store for turns: ``POST /internal/turn/store``.

A turn that runs as its own OS user (tenant boundary phase 3) cannot open
``state.db`` — that is the point. ``tools/neo_turn_store.py`` therefore
posts here instead, with the turn's principal token, and this route answers
with exactly what the in-process ScopedStore would have: the requester's
own tasks, nothing else. One endpoint; four read commands, the four
reminder commands the universally-taught snippet needs (user_settings /
create_reminder / list_reminders / cancel_reminder), and the three
continuation commands (create/list/cancel_continuation — a wake may target
ONLY the token's own task), every one bound to the TOKEN's requester —
never a payload-named user. No ``all_owners``: no
cross-user search for anyone.

The turn never names who it is; the token does (``broker.turn_principal``),
and a token for task N may only read as that token's requester. A super
admin's token reads as the super admin — the SAME scope as everyone else.
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .broker import _audit, _is_local, turn_principal
from ..org_settings import primary_user_email as _primary_email  # noqa: E402

log = logging.getLogger("neo.web.turn_store")
router = APIRouter()

COMMANDS = ("search", "task", "messages", "whoami",
            "user_settings", "create_reminder", "list_reminders", "cancel_reminder",
            "create_continuation", "list_continuations", "cancel_continuation")
_TASK_KEYS = ("task_number", "task_kind", "ai_title", "summary", "user_message",
              "owner_email", "last_active_at")
_MSG_KEYS = ("id", "author", "kind", "created_at", "body")


def _who(requester: str | None) -> str:
    import os

    return (requester or "").strip().lower() or _primary_email()


def _scoped(base: Any, requester: str | None) -> Any:
    return base.for_owner(_who(requester))


@router.post("/internal/turn/store")
async def turn_store_call(request: Request):
    if not _is_local(request):
        return JSONResponse({"ok": False, "error": "loopback_only"}, status_code=403)
    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    principal, err = turn_principal(request, base, None)
    if err is not None:
        return err
    if principal.get("unverified"):
        # ECHO_TURN_TOKEN_ENFORCE=0 downgrades a missing token for the broker
        # (a draft lands in the owner's own mailbox either way). A STORE READ
        # with no principal has no safe scope to fall to: refuse.
        _audit(base, "turn_store_no_principal", detail="/internal/turn/store")
        return JSONResponse({"ok": False, "error": "turn_token_required"}, status_code=403)
    cmd = str(payload.get("cmd") or "")
    if cmd not in COMMANDS:
        return JSONResponse({"ok": False, "error": "unknown_cmd"}, status_code=400)
    if payload.get("all_owners"):
        _audit(base, "all_owners_refused", task_number=principal.get("task_number"),
               requester=principal.get("requester"), detail="turn store")
        return JSONResponse({"ok": False, "error": "all_owners_not_available"}, status_code=403)
    requester = (principal.get("requester") or "").strip().lower() or None
    if requester is None:
        # A token minted with no requester: the task's owner when the owner
        # is alone in the task, otherwise NOBODY (multi-user phase 2). It
        # used to mean the instance's primary user, so a requesterless wake
        # on a member's task was booked under the super admin.
        from neo.web.turn_auth import requesterless_identity  # noqa: WPS433
        requester = requesterless_identity(base, int(principal.get("task_number") or 0))
        if requester is None:
            _audit(base, "turn_store_requester_unknown",
                   task_number=principal.get("task_number"), detail=cmd)
            return JSONResponse({"ok": False, "error": "requester_unknown"}, status_code=403)
    who = _who(requester)
    scoped = _scoped(base, requester)
    try:
        if cmd == "whoami":
            return {"ok": True, "result": {k: principal.get(k) for k in ("task_number", "requester", "expires_at")}}
        if cmd == "user_settings":
            # the token's requester, never a payload-named user
            return {"ok": True, "result": scoped.get_user_settings(who)}
        if cmd == "create_reminder":
            tn = payload.get("task_number")
            if tn is not None:
                # a reminder may only post into a thread this requester can see
                if scoped.get_task(int(tn)) is None:
                    _audit(base, "turn_store_task_not_visible", task_number=int(tn),
                           requester=who, detail="create_reminder")
                    return JSONResponse({"ok": False, "error": "task_not_visible"},
                                        status_code=403)
                from neo.web.turn_routes import reminder_refused  # noqa: WPS433
                why = reminder_refused(base, who, int(principal.get("task_number") or 0), tn)
                if why:
                    return JSONResponse({"ok": False, "error": "others_read_that_thread",
                                         "detail": why}, status_code=403)
            rid = scoped.create_reminder(
                user_email=who,                       # the TOKEN's requester
                text=str(payload.get("text") or ""),
                next_at=int(payload.get("next_at")),
                tz=str(payload.get("tz") or "America/Los_Angeles"),
                repeat_rule=payload.get("repeat_rule"),
                task_number=int(tn) if tn is not None else None,
                created_by=who,
                now=int(payload.get("now")),
                # 'agent' = Neo's own check-in; never rings the bell. Only
                # ever narrows what notifies, so the turn may set it freely.
                audience=("agent" if str(payload.get("audience") or "")
                          .strip().lower() == "agent" else "user"),
                # a retried wake: only ever makes this return an existing id
                retry_since=(int(payload["retry_since"])
                             if payload.get("retry_since") else None),
            )
            return {"ok": True, "result": int(rid)}
        if cmd == "list_reminders":
            status = payload.get("status") or "pending"
            if isinstance(status, list):
                status = tuple(status)
            limit = max(1, min(int(payload.get("limit") or 50), 200))
            rows = scoped.list_reminders(user_email=who, status=status, limit=limit)
            return {"ok": True, "result": rows}
        if cmd == "cancel_reminder":
            ok = scoped.cancel_reminder(int(payload.get("reminder_id")), user_email=who)
            return {"ok": True, "result": bool(ok)}
        if cmd == "create_continuation":
            # a continuation may wake ONLY the turn's own task — not another
            # task the requester can see. The token names the task; a payload
            # that names a different one is a caller bug, refused loudly.
            own_tn = principal.get("task_number")
            tn = payload.get("task_number")
            tn = int(tn) if tn is not None else own_tn
            if own_tn is None or int(tn) != int(own_tn):
                _audit(base, "turn_store_cont_wrong_task", task_number=tn,
                       requester=who, detail=f"token task={own_tn}")
                return JSONResponse(
                    {"ok": False, "error": "continuation_not_this_turns_task"},
                    status_code=403)
            from neo.core import continuations as _cont
            try:
                row = _cont.schedule(
                    scoped, user_email=who, task_number=int(tn),
                    directive=str(payload.get("directive") or ""),
                    deadline_secs=int(payload.get("deadline_secs") or 0),
                    wait_pid=(int(payload["wait_pid"])
                              if payload.get("wait_pid") else None),
                    wait_file=(str(payload["wait_file"])
                               if payload.get("wait_file") else None),
                    created_by=who,
                )
            except _cont.ContinuationError as e:
                return JSONResponse({"ok": False, "error": str(e)},
                                    status_code=400)
            return {"ok": True, "result": row}
        if cmd == "list_continuations":
            own_tn = principal.get("task_number")
            rows = scoped.list_continuations(
                user_email=who,
                task_number=int(own_tn) if own_tn is not None else None,
                status=payload.get("status") or "pending",
                limit=max(1, min(int(payload.get("limit") or 50), 200)))
            return {"ok": True, "result": rows}
        if cmd == "cancel_continuation":
            ok = scoped.cancel_continuation(
                int(payload.get("continuation_id")), user_email=who)
            return {"ok": True, "result": bool(ok)}
        if cmd == "search":
            topic = str(payload.get("topic") or "")
            limit = max(1, min(int(payload.get("limit") or 20), 200))
            rows = scoped.search_tasks_by_topic(topic, limit=limit)
            return {"ok": True, "result": [{k: r.get(k) for k in _TASK_KEYS} for r in rows]}
        tn = int(payload.get("task_number"))
        row = scoped.get_task(tn)
        if cmd == "task":
            return {"ok": True, "result": row}
        if row is None:
            return {"ok": True, "result": None}
        limit = max(1, min(int(payload.get("limit") or 40), 500))
        msgs = scoped.list_vulcan_messages(tn)
        return {"ok": True, "result": [{k: m.get(k) for k in _MSG_KEYS} for m in msgs[-limit:]]}
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "bad_args"}, status_code=400)
    except Exception as e:  # noqa: BLE001
        log.warning("turn store %s failed: %s", cmd, e, exc_info=True)
        return JSONResponse({"ok": False, "error": "store_error"}, status_code=500)


def register_router(app) -> None:
    app.include_router(router)
