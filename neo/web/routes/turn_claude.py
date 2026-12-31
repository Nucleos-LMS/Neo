"""Claude credential for a turn's own background job: ``POST /internal/turn/claude-auth``.

A turn runs as its own Linux account, and so does every job it starts
(``neo detach``). That account cannot read the service's settings or database,
so it cannot decide which Claude credential pays. It asks here with the turn's
token. The answer is what the turn itself was already started with: the
person's own seat, or the org key when the router says the org pays. Nothing
else is handed out, and only to loopback callers with a verified token.

``{"action": "auth"}``   -> ``{"env": {...}, "meter", "attempt_id", "receipt"}``
``{"action": "settle", "receipt", "attempt_id", "meter", "result"}``
                         -> the job's cost on the ledger, once per attempt.

The cost is what the job reports. It is booked under the token's own task and
person, and it never parks a seat: a claim from a turn must not move its
spending onto the org key.
"""
from __future__ import annotations

import hmac
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .broker import _is_local, turn_principal

log = logging.getLogger("neo.web.turn_claude")
router = APIRouter()

_RESULT_KEYS = ("is_error", "cost_known", "total_cost_usd", "modelUsage", "usage", "num_turns")


def _receipt(attempt_id: str, who: str, task: int, meter: str) -> str:
    from neo.core import turn_principal as tp
    return tp._sign(f"claude-auth|v1|{attempt_id}|{who}|{task}|{meter}")


def _no(error: str, status: int = 403, **more) -> JSONResponse:
    return JSONResponse({"ok": False, "error": error, **more}, status_code=status)


@router.post("/internal/turn/claude-auth")
async def claude_auth(request: Request):
    from starlette.concurrency import run_in_threadpool
    if not _is_local(request):
        return _no("loopback_only")
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    return await run_in_threadpool(_answer, request, body if isinstance(body, dict) else {})


def _answer(request: Request, body: dict):
    from neo.core import spawn_options as so
    from neo.web.turn_auth import requesterless_identity
    store = request.app.state.store
    base = getattr(store, "_base", None) or store
    p, err = turn_principal(request, base, None)
    if err is not None:
        return err
    if p.get("unverified"):
        return _no("turn_token_required")
    task = int(p.get("task_number") or 0)
    who = (p.get("requester") or "").strip().lower() or requesterless_identity(base, task)
    if not who:
        return _no("requester_unknown")
    action = str(body.get("action") or "")
    if action == "auth":
        d = so.auth_env({}, who, base)
        if not d.authorized:
            return _no("refused", reason=d.reason)
        env = {k: d.env.get(k) or "" for k in so.CREDENTIAL_ENV_NAMES}
        return JSONResponse({"ok": True, "env": env, "meter": d.meter, "reason": d.reason,
                             "requester": who, "task_number": task, "attempt_id": d.attempt_id,
                             "receipt": _receipt(d.attempt_id, who, task, d.meter)},
                            headers={"Cache-Control": "no-store"})
    if action == "settle":
        aid, meter = str(body.get("attempt_id") or ""), str(body.get("meter") or "")
        want = _receipt(aid, who, task, meter)
        if not hmac.compare_digest(want.encode(), str(body.get("receipt") or "").encode()):
            return _no("receipt_invalid")
        got = body.get("result") if isinstance(body.get("result"), dict) else {}
        res = {k: got.get(k) for k in _RESULT_KEYS}
        try:
            res["total_cost_usd"] = max(0.0, float(res["total_cost_usd"] or 0.0))
        except (TypeError, ValueError):
            res["total_cost_usd"], res["cost_known"] = 0.0, False
        for k in ("modelUsage", "usage"):
            res[k] = res[k] if isinstance(res[k], dict) else {}
        payer = f"seat:{who}" if meter == so.SEAT_METER else "org"
        res.update(meter=meter, attempt_id=aid, payer=payer)
        try:
            done, _ = so._settle_ledger(base, task, res, attempt_id=aid, payer=payer)
        except Exception:  # noqa: BLE001
            log.warning("job cost not booked for attempt %s", aid, exc_info=True)
            done = False
        return {"ok": bool(done)}
    return _no("unknown_action", 400)


def register_router(app) -> None:
    app.include_router(router)
