"""Ask before sending, for turns: ``POST /internal/turn/send-approval``.

Every send guard (neo/core/hooks) posts its tool call here. This route runs the
guard inside the service and holds the request open until the person has pressed
a button (send_answer.py), which the turn cannot do for them.

The answer goes back on that one request and nowhere else. The question is kept
in memory only while that request waits, so a yes cannot be read, repeated or
used for another call. The task and the requester shown in the question come
from the turn's token, never from the call. A Claude that Neo started without a
task has no token; its call is signed with the service secret, and it asks as
such.

The question goes to the person whose turn it is, in their own chat with the
bot, and only their answer counts. The primary user is asked where the settings
say, also for a turn that is nobody's in particular (the token names no
requester: primary-user semantics, as everywhere). Anybody else is found in
Slack by the exact address of their Neo account; somebody who cannot be found
there cannot approve, so nothing is sent.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import urllib.parse
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from neo.channels.slack.access import active_member_email, slack_account_problem
from neo.core import internal_auth, web_sessions
from neo.core.hooks import pretooluse_email_send, pretooluse_shared_post
from neo.core.turn_principal import HEADER, LEGACY_HEADER
from neo.domain import org_people

from .broker import _audit, _is_local, turn_principal

log = logging.getLogger("neo.web.send_approval")
router = APIRouter()

GUARDS = {
    "pretooluse_email_send.py": (pretooluse_email_send.is_send_tool, pretooluse_email_send.answer),
    "pretooluse_shared_post.py": (pretooluse_shared_post.is_share_tool, pretooluse_shared_post.answer),
}
MAX_BODY_BYTES = 9_000_000
# Questions waiting for an answer: one per task and few per person, so turns
# cannot flood somebody's chat and nobody uses up what the others need; and few
# in total, for the service's threads.
MAX_WAITING_EACH = 3
MAX_WAITING = 12
_waiting: dict[int, str] = {}
_lock = threading.Lock()


class NobodyToAsk(Exception):
    """The person whose turn it is cannot be asked in Slack."""


def _where_to_ask(base, requester: str) -> dict[str, str]:
    """The guard settings that send the question to ``requester``; none for the
    primary user, whose are the configured ones."""
    me = (base.resolve_alias(requester) or requester).strip().lower()
    first = org_people.primary_email(db=base)
    if (not me or me in (first, (base.resolve_alias(first) or "").strip().lower())
            or not first and (base.get_user(me) or {}).get("is_primary")):
        return {}
    if not active_member_email(me, db_path=web_sessions._path(base)):
        raise NobodyToAsk(f"{requester} is not a member here, so they cannot approve it")
    token = pretooluse_email_send._hook_bot_token(os.environ)
    if not token:
        raise NobodyToAsk("Slack is not connected, so nobody can be asked")
    slack = pretooluse_email_send.SlackClient(token, "")
    team = str(slack._read("auth.test", "").get("team_id") or "")
    if not team:
        raise NobodyToAsk("Slack did not say which workspace this is")
    for email in web_sessions.addresses(base, me):
        found = slack._api_get("users.lookupByEmail", urllib.parse.urlencode({"email": email}))
        if not found.get("ok") and found.get("error") == "users_not_found":
            continue
        user = found.get("user") or {}
        if not found.get("ok") or not user.get("id"):
            raise NobodyToAsk(f"Slack could not look up {email} ({found.get('error') or 'no answer'})")
        if (slack_account_problem(user, workspace_team=team)
                or user["profile"]["email"].strip().lower() != email):
            continue
        dm = slack._api_post("conversations.open", {"users": user["id"]})
        channel = str((dm.get("channel") or {}).get("id") or "")
        if not dm.get("ok") or not channel.startswith("D"):
            raise NobodyToAsk(f"the bot could not open a chat with {email} "
                              f"({dm.get('error') or 'no answer'})")
        return {"NEO_DM_CHANNEL": channel, "NEO_SLACK_PRIMARY_USER_ID": user["id"]}
    raise NobodyToAsk(f"no Slack account in this workspace has the address {me}. An approval "
                      "is asked in Slack, so their Slack email has to match their Neo account")


def _ask(answer, payload: dict, base, requester: str, asked_by: str) -> tuple[int, str]:
    try:
        theirs = _where_to_ask(base, requester)
    except NobodyToAsk as e:
        return pretooluse_email_send.EXIT_BLOCK, f"blocked: {e}. Leave it as a draft instead."
    if not theirs:
        return answer(payload, os.environ, asked_by=asked_by)
    # The sharing rules count for everybody. What one member answers applies to
    # their own call only, so their guard reads a copy and learns into it.
    rules = Path(os.environ.get("SHARE_JUDGMENT_RULES_PATH") or pretooluse_shared_post.RULES_PATH)
    with tempfile.TemporaryDirectory(prefix="neo-approval-") as tmp:
        copy = Path(tmp) / "rules.md"
        if rules.exists():
            copy.write_bytes(rules.read_bytes())
        return answer(payload, {**os.environ, **theirs,
                                "SHARE_JUDGMENT_RULES_PATH": str(copy)}, asked_by=asked_by)


def _refuse(status: int, error: str) -> JSONResponse:
    return JSONResponse({"ok": False, "error": error}, status_code=status)


async def _raw(request: Request) -> bytes:
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY_BYTES:
            return b""
    return bytes(raw)


def _parsed(raw: bytes) -> dict | None:
    try:
        out = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return out if isinstance(out, dict) else None


@router.post("/internal/turn/send-approval")
async def send_approval(request: Request):
    if not _is_local(request):
        return _refuse(403, "loopback_only")
    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    signature = request.headers.get(internal_auth.HEADER)
    if signature and not (request.headers.get(HEADER) or request.headers.get(LEGACY_HEADER)):
        raw = await _raw(request)
        if not internal_auth.verify(signature, str(request.url.path), raw):
            return _refuse(403, "unsigned_internal_call")
        principal = {"task_number": 0}
    else:
        principal, err = turn_principal(request, base, None)
        if err is not None:
            return err
        if principal.get("unverified") or not principal.get("task_number"):
            _audit(base, "send_approval_no_principal", detail=str(request.url.path))
            return _refuse(403, "turn_token_required")
        raw = await _raw(request)
    body = _parsed(raw)
    guard = GUARDS.get(str((body or {}).get("guard") or ""))
    payload = (body or {}).get("payload")
    if (guard is None or not isinstance(payload, dict)
            or not isinstance(payload.get("tool_name"), str)):
        return _refuse(400, "bad_call")
    is_mine, answer = guard
    if not is_mine(payload["tool_name"], payload.get("tool_input")):
        return {"ok": True, "decision": "allow", "message": ""}
    task = int(principal["task_number"])
    who = (principal.get("requester") or "").strip().lower() or "requester unknown"
    asked_by = f"task {task} ({who})" if task else "a Neo job with no task"
    with _lock:
        if (task in _waiting or len(_waiting) >= MAX_WAITING
                or list(_waiting.values()).count(who) >= MAX_WAITING_EACH):
            return _refuse(429, "another send is already waiting for an answer; "
                                "try again when it is settled")
        _waiting[task] = who

    started = False

    def ask() -> tuple[int, str]:
        nonlocal started
        started = True
        # The slot is freed by the thread that asks, not by the request: a
        # caller that hangs up cannot put a second question next to the first.
        try:
            return _ask(answer, payload, base, (principal.get("requester") or "").strip(), asked_by)
        finally:
            with _lock:
                _waiting.pop(task, None)

    try:
        code, message = await run_in_threadpool(ask)
    except Exception as e:  # noqa: BLE001 - no answer is a no
        log.warning("send approval failed for task %s: %s", task, e, exc_info=True)
        return _refuse(500, "approval_failed")
    finally:
        if not started:       # given up before a thread was free: no question exists
            with _lock:
                _waiting.pop(task, None)
    allowed = code == pretooluse_email_send.EXIT_ALLOW
    _audit(base, "send_approval", task_number=task, requester=who,
           detail=f"{payload['tool_name'][:200]}: {'allowed' if allowed else 'blocked'}")
    return {"ok": True, "decision": "allow" if allowed else "block",
            "message": message or ("" if allowed else "blocked: not approved")}


def register_router(app) -> None:
    app.include_router(router)
