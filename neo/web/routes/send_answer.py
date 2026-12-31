"""Where a person answers "may Neo send this?" (neo/core/send_questions.py).

Two ways in, and no third one:

* ``POST /internal/slack/send-answer``: a press of a button in Slack. Neo's
  Slack process passes on who pressed it, as Slack stamped it, in a call signed
  with the service secret.
* ``/approve/send/<id>``: a page for the signed-in person who was asked, for a
  Slack app that cannot receive presses, or a person without Slack. Opening it answers nothing; the
  buttons do. A turn's token is no sign-in here.
"""
from __future__ import annotations

import base64
import hashlib
import html
import logging
from urllib.parse import parse_qs, quote

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from neo.core import send_questions
from neo.core.send_questions import BOARD

from .auth import _user_from_session
from .broker import _audit, _is_local, _signed_internal_json

log = logging.getLogger("neo.web.send_answer")
router = APIRouter()


def _base(request: Request):
    store = request.app.state.store
    return getattr(store, "_base", store)


def _still_a_member(base, slack_id: str) -> bool:
    """Looked up again at the press: the question may be older than a removal."""
    from neo.core import identity
    from neo.web import draft_gate
    try:
        email = identity.resolve_identity(slack_user_id=slack_id, store=base)
        return not (draft_gate.removed(base, email or "")
                    or draft_gate.removed_slack(base, slack_id, email or ""))
    except Exception as e:  # noqa: BLE001 - not known is no yes
        log.warning("send answer: member check failed for %s: %s", slack_id[:40], e)
        return False


@router.post("/internal/slack/send-answer")
async def slack_answer(request: Request):
    if not _is_local(request):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    press = await _signed_internal_json(request)
    if press is None:
        return JSONResponse({"ok": False, "error": "unsigned_internal_call"}, status_code=403)
    who = str(press.get("slack_user_id") or "")
    yes = press.get("approve") is True

    def _count() -> str:
        if yes and not _still_a_member(_base(request), who):
            return "Neo could not confirm that you are a member here. Nothing was sent."
        return BOARD.press(
            str(press.get("question") or ""), yes, who=who,
            channel=str(press.get("channel") or ""), ts=str(press.get("ts") or ""),
            edited=press.get("edited") is not False)

    problem = await run_in_threadpool(_count)
    _audit(_base(request), "send_answer",
           detail=f"slack press by {who[:40]}: {'yes' if yes else 'no'}: {problem or 'counted'}")
    return {"ok": not problem, "detail": problem}


_CSS = """
body{font-family:system-ui;max-width:640px;margin:2rem auto;padding:0 1rem;line-height:1.5}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f3f4f6;padding:1rem;border-radius:8px}
button{font:inherit;padding:.6rem 1.2rem;margin-right:.6rem;border-radius:8px;border:1px solid #888}
.yes{background:#15803d;color:#fff}
"""
# The app-wide policy blocks inline styles, so this page names its own by hash
# and allows nothing else: no script, no frame, no outside address.
_CSP = ("default-src 'none'; style-src 'sha256-"
        + base64.b64encode(hashlib.sha256(_CSS.encode()).digest()).decode()
        + "'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        f"""<!doctype html><html><head><title>{html.escape(title)}</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>{_CSS}</style></head>
<body><h1>{html.escape(title)}</h1>{body}</body></html>""",
        status_code=status, headers={"Cache-Control": "no-store", "Referrer-Policy": "same-origin",
                                     "Content-Security-Policy": _CSP})


def _said(title: str, text: str, status: int = 200) -> HTMLResponse:
    return _page(title, f"<p>{html.escape(text)}</p>", status)


def _asked_person(request: Request, qid: str):
    """(question, email) for the person it was put to, else (response, '')."""
    user = _user_from_session(request) or {}
    email = str(user.get("email") or "").strip().lower()
    if not email or user.get("_turn_token") is not None:
        return RedirectResponse("/login?next=" + quote(f"/approve/send/{qid}", safe=""),
                                status_code=302), ""
    q = BOARD.look(qid)
    if q is None:
        return _said("No longer open", send_questions.GONE, 410), ""
    from neo.core import identity
    asked = q.email or identity.resolve_identity(slack_user_id=q.approver, store=_base(request))
    if not asked or asked.strip().lower() != email:
        return _said("Not yours to answer", send_questions.NOT_YOU, 403), ""
    return q, email


@router.get("/approve/send/{qid}")
def show(request: Request, qid: str):
    q, email = _asked_person(request, qid)
    if not email:
        return q
    if not q.placed.wait(5):
        return _said("Not ready", "The question is still being put. Reload this page.", 409)
    return _page("May Neo send this?", f"""<pre>{html.escape(html.unescape(q.text))}</pre>
<form method="post"><input type="hidden" name="form" value="{html.escape(q.form)}">
<button class="yes" name="answer" value="yes">Approve</button>
<button name="answer" value="no">Don't send</button></form>""")


@router.post("/approve/send/{qid}")
async def decide(request: Request, qid: str):
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > 10_000:
            return _said("Not counted", send_questions.CHANGED, 413)
    q, email = await run_in_threadpool(_asked_person, request, qid)
    if not email:
        return q
    form = parse_qs(raw.decode("utf-8", "replace"))
    answer = form.get("answer")
    if answer not in (["yes"], ["no"]):
        return _said("Not counted", "Press one of the two buttons.", 400)
    yes = answer == ["yes"]
    problem, ended = await run_in_threadpool(
        lambda: BOARD.web(qid, yes, form=(form.get("form") or [""])[0]))
    _audit(_base(request), "send_answer", requester=email,
           detail=f"page: {'yes' if yes else 'no'}: {problem or 'counted'}")
    if problem:
        return _said("Not counted", problem, 409)
    if ended:
        return _said("Your answer counted", ended)
    return _said("Approved" if yes else "Not sent",
                 "Neo goes on with this one send." if yes else "Neo does not send it.")


def register_router(app) -> None:
    app.include_router(router)
