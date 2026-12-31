"""The web app /api/connections: "Ask me first" on a shared sign-in.

An owner can leave an app's shared sign-in on "Ask me first". Then a member asks
here, the owner is told and says yes or no, and after a yes the member's Neo may
use it until the owner takes the yes back.

  * POST /api/connections/{slug}/request-borrow          ask (idempotent)
  * GET  /api/connections/borrow-requests                what waits for my answer,
                                                         what I asked for, and who
                                                         I have said yes to
  * POST /api/connections/borrow-requests/{id}/approve
  * POST /api/connections/borrow-requests/{id}/deny
  * POST /api/connections/{slug}/past-use                 yes or no for somebody who
                                                         used it before Neo asked
                                                         first (neo/core/past_use.py)
  * POST /api/connections/{slug}/take-back               end one person's yes

The asking, telling and answering is ``neo/domain/access_requests.py`` (kind
"connection"): the owner gets the same card, bell, push and email as for any
other request, and the task that was blocked is woken. The yes is a
``connection_grants`` row, which ``connections.shared_use_approved`` reads on
every use.

  * Only a CURRENT owner of the connection answers, read live. Never the asker,
    never a task's or a job's token.
  * A request tells that a connection exists and who asks. Never a token, never
    anything read through it.
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .auth import _user_from_session


router = APIRouter(prefix="/api")


def _unauth() -> JSONResponse:
    return JSONResponse({"error": "unauthenticated"}, status_code=401)


def _me(user: dict | None) -> str:
    """The signed-in account itself, not the read scope: asking and answering
    are always one login's own act."""
    return str((user or {}).get("email") or "").strip().lower()


def _store(request: Request):
    store = request.app.state.store
    return getattr(store, "_base", store)


def _ar():
    from neo.domain import access_requests  # noqa: WPS433
    return access_requests


def _connections():
    from neo.core import connections  # noqa: WPS433
    return connections


def _tap_only(user: dict) -> JSONResponse | None:
    from ..turn_auth import from_turn  # noqa: WPS433
    if not from_turn(user):
        return None
    return JSONResponse(
        {"error": "needs_owner_tap",
         "detail": "The connection's owner answers this themselves, signed in. "
                   "A task can't."}, status_code=403)


def _err(e) -> JSONResponse:
    return JSONResponse({"error": e.code, "detail": str(e), **e.extra},
                        status_code=e.status)


def public_row(row: dict) -> dict:
    return {"id": row["id"], "requester_email": row["requester"],
            "owner_email": row["owner"], "slug": row["rid"], "label": row["label"],
            "reason": row.get("reason") or None, "status": row["status"],
            "created_at": row["created_at"], "resolved_at": row.get("decided_at"),
            "resolved_by": row.get("decided_by")}


@router.post("/connections/{slug}/request-borrow")
async def request_borrow(slug: str, request: Request):
    import asyncio
    from ..turn_auth import INJECTED_MARK, from_turn  # noqa: WPS433
    from .access_requests import _notify  # noqa: WPS433
    user = _user_from_session(request)
    if not _me(user):
        return _unauth()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — no body is fine
        body = {}
    reason = str((body if isinstance(body, dict) else {}).get("reason") or "")
    task = user.get(INJECTED_MARK) if from_turn(user) else 0
    ar, store = _ar(), _store(request)
    try:
        row = await asyncio.to_thread(
            ar.create, store, requester=_me(user), task_number=int(task or 0),
            resource="connection", rid=(slug or "").strip().lower(), reason=reason,
            scope="standing", notify=_notify(store))
    except ar.AccessRequestError as e:
        return _err(e)
    if row.get("already"):
        return JSONResponse({"error": "already_allowed",
                             "detail": "You can already use this sign-in."},
                            status_code=409)
    return JSONResponse({"request": public_row(row)},
                        status_code=200 if row.get("duplicate") else 201)


def _granted_by_me(store, me: str) -> list[dict]:
    """Who may use a sign-in I own because an owner said yes. A co-owner sees
    the other owners' yeses too: any of them can end one."""
    c = _connections()
    out: dict[tuple[str, str], dict] = {}
    for g in store.list_connection_grants():
        slug, who = g["provider"], g["borrower_email"]
        if (slug, who) in out or me not in c.connection_approvers(slug):
            continue
        if c.shared_use_approved(who, slug):
            out[(slug, who)] = {
                "slug": slug, "label": _ar()._label_for("connection", slug),  # noqa: SLF001
                "borrower_email": who, "granted_by": g["granted_by"],
                "since": g["created_at"]}
    return list(out.values())


@router.get("/connections/borrow-requests")
def list_borrow_requests(request: Request):
    me = _me(_user_from_session(request))
    if not me:
        return _unauth()
    from neo.core import past_use  # noqa: WPS433
    ar = _ar()
    incoming, outgoing = ar.connection_requests(me)
    return JSONResponse({"incoming": [public_row(r) for r in incoming],
                         "outgoing": [public_row(r) for r in outgoing],
                         "past": past_use.waiting_for(me),
                         "granted": _granted_by_me(_store(request), me)})


def _answer(request: Request, request_id: str, decision: str) -> JSONResponse:
    from .access_requests import after_decision  # noqa: WPS433
    user = _user_from_session(request)
    me = _me(user)
    if not me:
        return _unauth()
    refused = _tap_only(user)
    if refused:
        return refused
    ar = _ar()
    row = ar.get(request_id)
    if row is None or row["resource"] != "connection":
        return JSONResponse({"error": "not_found"}, status_code=404)
    try:
        row = ar.decide(request_id, clicker=me, decision=decision,
                        scope="standing", store=_store(request))
    except ar.AccessRequestError as e:
        return _err(e)
    after_decision(request.app, row)
    return JSONResponse({"request": public_row(row)})


@router.post("/connections/borrow-requests/{request_id}/approve")
def approve_borrow(request_id: str, request: Request):
    return _answer(request, request_id, "approve")


@router.post("/connections/borrow-requests/{request_id}/deny")
def deny_borrow(request_id: str, request: Request):
    return _answer(request, request_id, "deny")


@router.post("/connections/{slug}/past-use")
async def answer_past_use(slug: str, request: Request):
    import asyncio
    from neo.core import past_use  # noqa: WPS433
    user = _user_from_session(request)
    me = _me(user)
    if not me:
        return _unauth()
    refused = _tap_only(user)
    if refused:
        return refused
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("approve"), bool):
        return JSONResponse({"error": "bad_answer"}, status_code=400)
    try:
        await asyncio.to_thread(
            past_use.answer, _store(request), me=me, slug=(slug or "").strip().lower(),
            person=str(body.get("email") or "").strip().lower(), yes=body["approve"])
    except _ar().AccessRequestError as e:
        return _err(e)
    return JSONResponse({"ok": True})


@router.post("/connections/{slug}/take-back")
async def take_back(slug: str, request: Request):
    """End one person's yes. A task may do this too: it only narrows."""
    import asyncio
    me = _me(_user_from_session(request))
    if not me:
        return _unauth()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    who = str((body if isinstance(body, dict) else {}).get("email") or "").strip().lower()
    slug = (slug or "").strip().lower()
    store = _store(request)

    def end() -> int | None:
        if me not in _connections().connection_approvers(slug):
            return None
        # They may have been named by another address of the same person.
        person = _connections().canonical_user(email=who) or who
        return sum(bool(store.revoke_connection_grant(g["owner_email"], person, slug))
                   for g in store.list_connection_grants(borrower_email=person)
                   if g["provider"] == slug) if who else 0

    ended = await asyncio.to_thread(end)
    if ended is None:
        return JSONResponse({"error": "not_owner",
                             "detail": "Only this connection's owner can do that."},
                            status_code=403)
    if not ended:
        return JSONResponse({"error": "no_yes", "detail":
                             "There is no yes for that person to take back."},
                            status_code=404)
    return JSONResponse({"ok": True, "ended": ended})


def register_router(app) -> None:
    app.include_router(router)
