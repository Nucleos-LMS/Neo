"""Access-request API (``/api/access-requests``). See neo/domain/access_requests.py.

  * ``POST /api/access-requests`` — file one. From a TURN token the requester is
    the token's principal and the requesting task is the token's task (the body
    cannot name either). A signed-in human may file one for a task they can open.
  * ``GET  /api/access-requests`` — requests the caller made or must decide.
  * ``POST /api/access-requests/{id}/decide`` — the recipient's Approve / Deny,
    ``{"decision": "approve"|"deny", "scope": "run"|"standing",
    "reply": "<optional text relayed to the requesting task>",
    "items": [<indices to approve; the rest are denied>]}``. Turn tokens
    are refused: deciding is a human tap, never an agent's call.

Resources: app, device, app_owner, thread, vault, connection (an app's shared
sign-in; the Integrations page asks through routes/grants.py), decision (``"to"`` names
the org member, ``"question"`` the ask), or ``"items": [...]`` for a bundle
to one person.

``poll_access_requests(app)`` rides the ~90s reconcile loop (and is kicked
right after a decision) to wake the requesting task.
"""
from __future__ import annotations

import asyncio
import logging
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .auth import _user_from_session

router = APIRouter(prefix="/api/access-requests")
log = logging.getLogger("neo.web.access_requests")


def _ar():
    from neo.domain import access_requests  # noqa: WPS433
    return access_requests


def _is_turn(user: dict | None) -> bool:
    return bool(user) and user.get("provider") == "turn-token"


def _base_store(store):
    return store._base if hasattr(store, "_base") else store  # noqa: SLF001


def _err(e) -> JSONResponse:
    return JSONResponse({"ok": False, "error": e.code, "detail": str(e), **e.extra},
                        status_code=e.status)


def _norm_resource(body: dict) -> str:
    return str(body.get("resource") or "").strip().lower()


def _person_name(email: str) -> str:
    """Full display name for the screen ("Request sent to Alex Rivera")."""
    try:
        from neo.domain import org_people  # noqa: WPS433
        return org_people.display_name(email, first=False) or email
    except Exception:  # noqa: BLE001
        return email


def _ring_requester(store, row: dict) -> bool:
    """The answer to a request filed from a screen (no requesting task): one
    bell row for the requester, linking to the thread when it was approved."""
    from neo.core import notify_user, org_config  # noqa: WPS433
    approved = row.get("status") == "approved"
    who = _person_name(row.get("decided_by") or row.get("owner") or "")
    its = _ar().items_of(row)
    thread = next((it for it in its if it.get("resource") == "thread"), None)
    what = ((thread or {}).get("title") or row.get("label") or "your request")[:90]
    tn = int(thread["rid"]) if thread and str(thread.get("rid") or "").isdigit() else None
    page = f"/app/tasks/{tn}" if tn else (
        "/app/integrations" if row.get("resource") == "connection" else "")
    base = org_config.public_base_url().rstrip("/")
    notify_user.persist_inapp(
        store, to_email=row["requester"], kind="mention",
        title=(f"{who} gave you access" if approved else f"{who} declined your access request"),
        body=what,
        url=(f"{base}{page}" if approved and page else ""),
        task_number=tn if approved else None, channels=[],
        ref=f"access-answer:{row['id']}")
    return True


def _notify(store):
    def ring(row: dict, meta: dict) -> None:
        from neo.core import notify_user
        from neo.core import org_config
        notify_user.notify_request(
            store, to_email=row["owner"], row=row, meta=meta,
            base_url=org_config.public_base_url())
    return ring


@router.post("")
async def file_request(request: Request):
    user = _user_from_session(request)
    if not user:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    store = request.app.state.store
    if _is_turn(user):
        from ..turn_auth import INJECTED_MARK
        task_number = user.get(INJECTED_MARK)
    elif _norm_resource(body) == "thread" and body.get("task_number") in (None, "", 0):
        # A person asking for a thread from its "You don't have access" screen:
        # there is no task of THEIRS that is blocked, so the
        # request has no requesting task (0) and the answer rings their bell.
        # Org members only, the same line the screen itself draws: a guest
        # gets the plain 404 and cannot use this to probe task numbers.
        if not _ar().is_org_member(user.get("email")):
            return JSONResponse({"error": "not_found"}, status_code=404)
        task_number = 0
    else:
        try:
            task_number = int(body.get("task_number"))
        except (TypeError, ValueError):
            return JSONResponse({"error": "task_number_required"}, status_code=400)
        from .api import _can_access  # noqa: WPS433
        task = store.get_task(task_number)
        if not task or not _can_access(task, request):
            return JSONResponse({"error": "not_found"}, status_code=404)
    if not isinstance(task_number, int):
        return JSONResponse({"error": "task_number_required"}, status_code=400)
    ar = _ar()
    try:
        row = await asyncio.to_thread(
            ar.create, store,
            requester=(user.get("email") or ""), task_number=task_number,
            resource=str(body.get("resource") or ("bundle" if body.get("items") else "")),
            rid=str(body.get("id") or body.get("slug") or body.get("device_id") or ""),
            # A decision names its recipient ("to"); an owned resource's
            # owner is resolved server-side whatever this says.
            owner_hint=str(body.get("to") or body.get("recipient") or body.get("owner") or ""),
            items=(body.get("items") if isinstance(body.get("items"), list) else None),
            question=str(body.get("question") or ""),
            label=str(body.get("label") or ""),
            reason=str(body.get("reason") or ""),
            scope=str(body.get("scope") or "run"),
            notify=_notify(store))
    except ar.AccessRequestError as e:
        return _err(e)
    if row.get("already"):
        return JSONResponse({"ok": True, "already": True, "status": "approved",
                             "detail": "You already have access; just retry the work."})
    return JSONResponse({
        "ok": True, "request_id": row["id"], "status": row["status"],
        "owner": row["owner"], "owner_name": _person_name(row["owner"]),
        "resource": row["resource"], "id": row["rid"],
        "label": row["label"], "duplicate": bool(row.get("duplicate")),
        "items": len(_ar().items_of(row)),
        "detail": (f"Waiting on {row['owner']} (their card is in Neo and they were "
                   "notified). This task is woken when they decide; end the turn and "
                   "tell the requester who was asked."),
    })


@router.get("")
def list_requests(request: Request):
    user = _user_from_session(request)
    if not user:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    return JSONResponse({"requests": _ar().list_for(user.get("email") or "")})


def after_decision(app, row: dict) -> None:
    """Close the owner's card, and tell the asker now rather than on the next
    ~90s sweep."""
    _ar().settle_card(app.state.store, row)
    try:
        poll_access_requests(app)
    except Exception:  # noqa: BLE001 — the sweep retries
        log.warning("access request %s: immediate sweep failed", row.get("id"), exc_info=True)


@router.post("/{request_id}/decide")
async def decide_request(request_id: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    if _is_turn(user):
        return JSONResponse({"error": "access_decision_needs_owner",
                             "detail": "Approving or denying access is the owner's "
                                       "tap on the card, never a turn's call."},
                            status_code=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    ar = _ar()
    try:
        row = await asyncio.to_thread(
            ar.decide, request_id, clicker=user.get("email"),
            decision=str(body.get("decision") or ""),
            scope=(str(body.get("scope")) if body.get("scope") else None),
            reply=str(body.get("reply") or ""),
            items=(body.get("items") if isinstance(body.get("items"), list) else None),
            store=_base_store(request.app.state.store))
    except ar.AccessRequestError as e:
        return _err(e)
    except PermissionError:
        return JSONResponse({"ok": False, "error": "not_owner"}, status_code=403)
    await asyncio.to_thread(after_decision, request.app, row)
    return JSONResponse({"ok": True, "status": row["status"], "scope": row.get("scope"),
                         "expires_at": row.get("expires_at"),
                         "item_status": [it.get("status") or row["status"]
                                         for it in ar.items_of(row)]})


def _wake(app, store, row: dict) -> bool:
    """Re-enter the requesting task as a real turn, with the continuation
    authorship contract: always authored 'reminder' (a machine wake is never a
    person) with the requester as the row's principal, so the turn
    runs as THEM and the new grant applies."""
    from .tasks import MACHINE_AUTHOR, _run_composer_message  # noqa: WPS433
    if not _ar().has_requesting_task(row):
        return _ring_requester(store, row)
    task = store.get_task(int(row["task_number"]))
    if not task:
        return True  # task gone: nothing to wake, retire the row
    requester = (row.get("requester") or "").strip().lower()
    _run_composer_message(app=app, store=app.state.store, task=task,
                          body=_ar().wake_body(row), origin="reminder",
                          author=MACHINE_AUTHOR,
                          principal=(requester or None))
    return True


def poll_access_requests(app) -> dict:
    store = app.state.store
    base = store._base if hasattr(store, "_base") else store  # noqa: SLF001
    return _ar().sweep(base, wake=lambda row: _wake(app, base, row), now=int(time.time()))


def register_router(app) -> None:
    app.include_router(router)
