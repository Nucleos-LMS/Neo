"""The HTTP side of ``neo/core/service_send.py``.

For the turn (loopback and its token):
  POST /internal/turn/send         {"path", "request", "files": [{"name", "data_b64"}]}
  POST /internal/turn/send-status  {"id", "wait": seconds, at most 25}
  POST /internal/turn/read         {"read", "args"}

For the person (their signed-in session; a turn or job token is refused here
and by ``turn_auth.HUMAN_TAP_ROUTES``):
  GET  /api/held-sends             the questions waiting for them
  GET  /api/held-sends/{id}        one question, whole
  POST /api/held-sends/{id}/decide {"digest", "yes": true|false}
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from neo.core import service_send as S
from neo.web.turn_auth import INJECTED_MARK, JOB_MARK, requesterless_identity

from .broker import _audit, _is_local, turn_principal

log = logging.getLogger("neo.web.service_send")
router = APIRouter()

MAX_BODY_BYTES = 36_000_000     # MAX_FILE_BYTES as base64, and the text
MAX_WAIT_S = 25


def _refuse(e: S.Refused) -> JSONResponse:
    # A refusal comes before any send, so a 5xx one must not read as "may have gone out".
    return JSONResponse({"ok": False, "error": e.code, "message": str(e),
                         **({"status": "failed"} if e.status >= 500 else {})}, status_code=e.status)


def _base(request: Request):
    store = request.app.state.store
    return getattr(store, "_base", None) or store


async def _body(request: Request) -> dict:
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY_BYTES:
            raise S.Refused("too_big", "the request is too large", 413)
    try:
        out = json.loads(bytes(raw))
    except (ValueError, RecursionError):
        out = None
    if not isinstance(out, dict):
        raise S.Refused("bad_call", "the body must be a JSON object")
    return out


def _caller(request: Request) -> S.Caller | JSONResponse:
    if not _is_local(request):
        raise S.Refused("loopback_only", status=403)
    base = _base(request)
    p, err = turn_principal(request, base, None)
    if err is not None:
        return err
    if p.get("unverified") or not p.get("task_number"):
        _audit(base, "service_send_no_principal", detail=str(request.url.path))
        raise S.Refused("turn_token_required", status=403)
    task = int(p["task_number"])
    who = (p.get("requester") or "").strip().lower() or requesterless_identity(base, task)
    if not who:
        _audit(base, "service_send_requester_unknown", task_number=task)
        raise S.Refused("requester_unknown", status=403)
    return S.Caller(store=base, requester=who, task_number=task)


async def _turn_call(request: Request, work):
    try:
        caller = _caller(request)
        if isinstance(caller, JSONResponse):
            return caller
        return {"ok": True, **await work(caller, await _body(request))}
    except S.Refused as e:
        return _refuse(e)
    except Exception as e:  # noqa: BLE001 - an error may quote a key: type only
        log.error("%s failed: %s", request.url.path, type(e).__name__)
        return JSONResponse({"ok": False, "error": "unknown", "message":
                             f"{type(e).__name__}. If this was a send, it may have gone out: do not repeat it."},
                            status_code=500)


@router.post("/internal/turn/send")
async def turn_send(request: Request):
    async def work(caller, body):
        if not isinstance(body.get("path"), str) or not isinstance(body.get("request"), dict):
            raise S.Refused("bad_call", "path and request are needed")
        return await run_in_threadpool(S.hold, caller, body["path"], body["request"], body.get("files"))
    return await _turn_call(request, work)


@router.post("/internal/turn/send-status")
async def turn_send_status(request: Request):
    async def work(caller, body):
        try:
            end = time.monotonic() + max(0, min(float(body.get("wait") or 0), MAX_WAIT_S))
        except (TypeError, ValueError):
            raise S.Refused("bad_call", "wait must be a number") from None
        while True:
            v = await run_in_threadpool(S.view, caller.store, str(body.get("id") or ""), caller)
            if v["status"] not in S.OPEN or time.monotonic() >= end:
                return v
            await asyncio.sleep(1)
    return await _turn_call(request, work)


@router.post("/internal/turn/read")
async def turn_read(request: Request):
    async def work(caller, body):
        args = body.get("args") or {}
        if not isinstance(body.get("read"), str) or not isinstance(args, dict):
            raise S.Refused("bad_call", "read and args are needed")
        return {"result": await run_in_threadpool(S.read, caller, body["read"], args)}
    return await _turn_call(request, work)


def _person(request: Request) -> str:
    user = request.session.get("user")
    if not isinstance(user, dict) or not user.get("email"):
        raise S.Refused("sign_in", status=401)
    if user.get(INJECTED_MARK) is not None or user.get(JOB_MARK):
        raise S.Refused("human_tap_only", status=403)
    return str(user["email"]).strip().lower()


@router.get("/api/held-sends")
async def held_sends(request: Request):
    try:
        return {"ok": True, "waiting": await run_in_threadpool(
            S.questions, _base(request), _person(request))}
    except S.Refused as e:
        return _refuse(e)


@router.get("/api/held-sends/{send_id}")
async def held_send(send_id: str, request: Request):
    try:
        return {"ok": True, **await run_in_threadpool(
            S.question, _base(request), send_id, _person(request))}
    except S.Refused as e:
        return _refuse(e)


@router.post("/api/held-sends/{send_id}/decide")
async def held_send_decide(send_id: str, request: Request):
    try:
        who = _person(request)
        # JSON only: a form on another page cannot send this without asking first.
        if (request.headers.get("content-type") or "").split(";")[0].strip().lower() != "application/json":
            raise S.Refused("bad_call", "JSON only", 415)
        body = await _body(request)
        if not isinstance(body.get("yes"), bool) or not isinstance(body.get("digest"), str):
            raise S.Refused("bad_call", "digest and yes are needed")
        return {"ok": True, **await run_in_threadpool(
            lambda: S.decide(_base(request), send_id, body["digest"], by=who,
                             yes=body["yes"], via="web"))}
    except S.Refused as e:
        return _refuse(e)


def register_router(app) -> None:
    S.load_paths()
    app.include_router(router)
