"""Self-serve phone numbers (``/api/phone``) — PSTN auth slice 2.

A number registered + VERIFIED here signs in as its owner when it calls the
org's line (``neo/channels/voice/phone_auth.resolve_caller``). Verification
is a one-time code delivered by voice call (default) or text
(``neo/channels/voice/sms_verify``). Everything here acts on
the SESSION REQUESTER's own account only:

  * ``GET    /api/phone/numbers``            — the requester's numbers;
  * ``POST   /api/phone/register`` {number, channel?} — register to the
    requester and deliver a code; ``channel`` is "call" | "sms" (omitted =
    the org default, normally "call"); the response names the channel used
    (never another account; super-admin-for-others stays the Python path in
    phone_auth);
  * ``POST   /api/phone/verify`` {number, code};
  * ``DELETE /api/phone/numbers/{number}``   — own numbers only (a super
    admin is NOT widened here either — someone else's number answers 404,
    never revealing that it exists).

register/verify are also rate-limited per requester in-process, on top of
sms_verify's per-number throttle — a requester cycling numbers can't use us
as an SMS cannon, and can't spray guesses across many pending codes.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict, deque

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .auth import _user_from_session

router = APIRouter(prefix="/api/phone")
log = logging.getLogger("neo.web.phone")

# (limit, window seconds) per requester
REGISTER_LIMIT = (10, 3600)
VERIFY_LIMIT = (20, 3600)
_HITS: dict[tuple[str, str], deque] = defaultdict(deque)
_HITS_LOCK = threading.Lock()


def _rate_ok(kind: str, email: str, limit: tuple[int, int]) -> int:
    """0 if allowed (and recorded), else seconds until the next slot."""
    n, window = limit
    now = time.time()
    with _HITS_LOCK:
        q = _HITS[(kind, email)]
        while q and now - q[0] >= window:
            q.popleft()
        if len(q) >= n:
            return max(1, int(window - (now - q[0])))
        q.append(now)
    return 0


def _me(request: Request):
    user = _user_from_session(request)
    email = ((user or {}).get("email") or "").strip().lower()
    if not email:
        return None, JSONResponse({"error": "unauthenticated"}, status_code=401)
    return email, None


async def _body(request: Request):
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return None
    return body if isinstance(body, dict) else None


def _numbers(email: str) -> list[dict]:
    from neo.channels.voice import phone_auth, sms_verify

    out = []
    for row in phone_auth.list_numbers(email):
        item = dict(row)
        if not row["verified"]:
            item["pending"] = sms_verify.pending(row["number"])
        out.append(item)
    return out


@router.get("/numbers")
def list_numbers(request: Request):
    me, err = _me(request)
    if err:
        return err
    return {"numbers": _numbers(me)}


@router.post("/register")
async def register(request: Request):
    me, err = _me(request)
    if err:
        return err
    body = await _body(request)
    if body is None:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    from neo.channels.voice import phone_auth, sms_verify

    canon = phone_auth.normalize(str(body.get("number") or ""))
    if not canon:
        return JSONResponse({"error": "invalid_number",
                             "hint": "Use E.164, e.g. +14135550100"}, status_code=422)
    channel = body.get("channel")
    if channel not in (None, ""):
        channel = str(channel).strip().lower()
        if channel not in sms_verify.CHANNELS:
            return JSONResponse({"error": "invalid_channel",
                                 "hint": "channel is 'call' or 'sms'"}, status_code=422)
    else:
        channel = None
    wait = _rate_ok("register", me, REGISTER_LIMIT)
    if wait:
        return JSONResponse({"error": "rate_limited", "retry_after": wait},
                            status_code=429, headers={"Retry-After": str(wait)})
    try:
        # actor == email == requester: self-serve only, by construction.
        result = sms_verify.start_verification(me, canon, me, channel=channel)
    except sms_verify.Throttled as e:
        return JSONResponse({"error": "throttled", "detail": str(e),
                             "retry_after": e.retry_after},
                            status_code=429, headers={"Retry-After": str(e.retry_after)})
    except sms_verify.SendFailed as e:
        return JSONResponse({"error": "send_failed", "detail": str(e),
                             "channel": channel or sms_verify.default_channel()},
                            status_code=502)
    except PermissionError as e:
        return JSONResponse({"error": "forbidden", "detail": str(e)}, status_code=403)
    except ValueError as e:
        msg = str(e)
        code = "number_taken" if "already registered" in msg else "invalid"
        return JSONResponse({"error": code, "detail": msg}, status_code=409
                            if code == "number_taken" else 422)
    log.info("phone register %s by %s sent=%s channel=%s", canon, me,
             result.get("sent"), result.get("channel"))
    return {"ok": True, **result, "numbers": _numbers(me)}


@router.post("/verify")
async def verify(request: Request):
    me, err = _me(request)
    if err:
        return err
    body = await _body(request)
    if body is None:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    from neo.channels.voice import phone_auth, sms_verify

    canon = phone_auth.normalize(str(body.get("number") or ""))
    if not canon:
        return JSONResponse({"error": "invalid_number"}, status_code=422)
    # Own numbers only — even for a super admin (that path is Python-side).
    if not any(r["number"] == canon for r in phone_auth.list_numbers(me)):
        return JSONResponse({"error": "not_found"}, status_code=404)
    wait = _rate_ok("verify", me, VERIFY_LIMIT)
    if wait:
        return JSONResponse({"error": "rate_limited", "retry_after": wait},
                            status_code=429, headers={"Retry-After": str(wait)})
    try:
        result = sms_verify.check_code(canon, str(body.get("code") or ""), me)
    except PermissionError:
        return JSONResponse({"error": "not_found"}, status_code=404)
    if not result.get("ok"):
        return JSONResponse({"error": result.get("reason") or "wrong_code", **result},
                            status_code=400)
    log.info("phone verified %s by %s", canon, me)
    return {"ok": True, "number": canon, "numbers": _numbers(me)}


@router.delete("/numbers/{number}")
def remove(number: str, request: Request):
    me, err = _me(request)
    if err:
        return err
    from neo.channels.voice import phone_auth, sms_verify

    canon = phone_auth.normalize(number)
    if not canon or not any(r["number"] == canon for r in phone_auth.list_numbers(me)):
        return JSONResponse({"error": "not_found"}, status_code=404)
    try:
        phone_auth.unregister(canon, me)
    except PermissionError:
        return JSONResponse({"error": "not_found"}, status_code=404)
    sms_verify.discard(canon)
    log.info("phone %s removed by %s", canon, me)
    return {"ok": True, "numbers": _numbers(me)}


def register_router(app) -> None:
    app.include_router(router)
