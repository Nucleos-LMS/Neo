"""Asking before anything goes to an outside AI company.

    GET  /api/me/ai-companies   the companies really connected, and my answers
    POST /api/me/ai-companies   {"shown": [...], "agreed": [...]}

Only the person can answer, in their own signed-in browser: Neo working for
them may read the answers but never change them.
"""
from __future__ import annotations

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from neo.core import ai_consent
from neo.web.turn_auth import INJECTED_MARK, JOB_MARK

from .auth import _user_from_session
from .password_auth import _body, _store

router = APIRouter()
_NO_STORE = {"Cache-Control": "no-store"}


def _err(code: str, status: int) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status, headers=_NO_STORE)


def _me(request: Request) -> str:
    user = _user_from_session(request)
    return ((user.get("email") if isinstance(user, dict) else user) or "").strip().lower()


def _services(value) -> list[str] | None:
    if not isinstance(value, list) or len(value) > 50 \
            or not all(isinstance(v, str) and len(v) <= 64 for v in value):
        return None
    return value


@router.get("/api/me/ai-companies")
def ai_companies(request: Request):
    email = _me(request)
    if not email:
        return _err("unauthenticated", 401)
    try:
        return JSONResponse(ai_consent.state(email, db=_store(request)), headers=_NO_STORE)
    except ai_consent.Unreadable:
        return _err("unavailable", 503)


@router.post("/api/me/ai-companies")
async def answer_ai_companies(request: Request):
    email = _me(request)
    if not email:
        return _err("unauthenticated", 401)
    raw = request.session.get("user")
    if isinstance(raw, dict) and (raw.get(INJECTED_MARK) or raw.get(JOB_MARK)):
        return _err("human_only", 403)
    if "application/json" not in (request.headers.get("content-type") or "").lower():
        return _err("json_required", 415)   # a plain cross-site form cannot send this
    data = await _body(request)
    shown, agreed = _services(data.get("shown")), _services(data.get("agreed"))
    if not shown or agreed is None:
        return _err("bad_answer", 400)
    out = await run_in_threadpool(
        lambda: ai_consent.record(email, agreed, shown, db=_store(request)))
    return JSONResponse(out, headers=_NO_STORE)


def register_router(app: FastAPI) -> None:
    app.include_router(router)
