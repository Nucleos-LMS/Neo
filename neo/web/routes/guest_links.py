"""Guest-link API — ``/api/guest/*`` plus the owner's revoke.

Every route answers 404 when the org setting ``guest_links_enabled`` is off.

Guest flow (no account):
  POST /api/guest/open         {token}  verify the link, start a PENDING
                                        guest session in this browser
  POST /api/guest/code/send             mail a 6-digit code to the INVITED
                                        address (rate-limited)
  POST /api/guest/code/verify  {code}   confirm it -> session verified
  GET  /api/guest/task                  the ONE task, read-only, minimal
  GET  /api/guest/attachments/{name}    that task's files only
  POST /api/guest/leave                 drop the guest session

Owner:
  DELETE /api/tasks/{n}/participants/{email}/guest-link   revoke the link(s)
                                                          (share stays)

Read-only by design (v1): no route here writes to the task or runs a turn.
The deny-by-default middleware (``neo/web/guest_guard.py``) keeps a guest
session off every other /api route.
"""
from __future__ import annotations

from neo.core.legacy_names import msg_is_owner
import logging
import mimetypes
import re
import sys
import urllib.parse
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

_REPO = str(Path(__file__).resolve().parents[3])
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from neo.core import guest_links as gl  # noqa: E402
from neo.core import web_sessions  # noqa: E402
from neo.web.session_guard import session_sids  # noqa: E402

router = APIRouter()
log = logging.getLogger("neo.web.guest_links")

_ERR_STATUS = {
    "disabled": 404, "invalid": 404, "expired": 410, "revoked": 404,
    "no_guest_session": 401, "code_required": 401, "rate_limited": 429,
    "send_failed": 502, "no_code": 400, "expired_code": 400,
    "too_many_attempts": 429, "wrong_code": 400, "no_signing_secret": 503,
    "not_shared": 404, "no_store": 503,
}


def _err(e: gl.GuestLinkError) -> JSONResponse:
    status = _ERR_STATUS.get(e.code, 400)
    # A disabled feature is indistinguishable from a route that doesn't exist.
    body = {"error": "not_found"} if e.code == "disabled" else {"error": e.code}
    if e.code == "rate_limited" and e.detail.isdigit():
        body["retry_after"] = int(e.detail)
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


def _off() -> JSONResponse:
    return JSONResponse({"error": "not_found"}, status_code=404)


def _store(request: Request):
    return request.app.state.store


def _base(store):
    return store._base if hasattr(store, "_base") else store


def _task_title(task: dict, tn: int) -> str:
    return (task.get("ai_title") or task.get("summary") or f"Shared conversation #{tn}")[:140]


async def _json(request: Request) -> dict:
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# guest flow
# ---------------------------------------------------------------------------
@router.post("/api/guest/open")
async def guest_open(request: Request):
    store = _store(request)
    if not gl.enabled(store):
        return _off()
    payload = await _json(request)
    try:
        ident = gl.verify(store, str(payload.get("token") or ""))
    except gl.GuestLinkError as e:
        return _err(e)
    cur = gl.start_session(request.session, ident)
    return JSONResponse({
        "ok": True,
        "verified": bool(cur.get("v")),
        "email_hint": gl.mask_email(ident["email"]),
    }, headers={"Cache-Control": "no-store"})


@router.post("/api/guest/code/send")
def guest_code_send(request: Request):
    store = _store(request)
    if not gl.enabled(store):
        return _off()
    try:
        ident = gl.session_ident(store, request.session, require_verified=False)
        masked = gl.send_code(store, ident)
    except gl.GuestLinkError as e:
        return _err(e)
    return JSONResponse({"ok": True, "sent_to": masked},
                        headers={"Cache-Control": "no-store"})


@router.post("/api/guest/code/verify")
async def guest_code_verify(request: Request):
    store = _store(request)
    if not gl.enabled(store):
        return _off()
    payload = await _json(request)
    try:
        ident = gl.session_ident(store, request.session, require_verified=False)
        gl.check_code(store, ident, str(payload.get("code") or ""))
    except gl.GuestLinkError as e:
        return _err(e)
    gl.mark_verified(request.session)
    gl.mark_opened(store, ident["jti_sha"])
    return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})


@router.post("/api/guest/leave")
def guest_leave(request: Request):
    if not gl.enabled(_store(request)):
        return _off()
    try:
        web_sessions.end(_store(request), session_sids(
            {gl.SESSION_KEY: request.session.get(gl.SESSION_KEY)}))
    except Exception:  # noqa: BLE001 - this browser still leaves
        log.error("leaving a guest link could not be recorded", exc_info=True)
    gl.end_session(request.session)
    return JSONResponse({"ok": True})


_MARKER_LINE = re.compile(
    r"^\s*\[(?:DRAFT_CARD|CONNECT_CARD|SECRET_CARD|TOOLS|SUMMARY|TITLE)\b[^\n]*\]\s*$",
    re.M,
)


def _guest_url(url: str, tn: int) -> str | None:
    """Rewrite this task's attachment URL to the guest route; None for any
    URL pointing at another task's files (the guest cannot open those)."""
    m = re.match(r"^/api/tasks/(\d+)/attachments/([^?#]+)", url or "")
    if not m:
        return url
    if int(m.group(1)) != tn:
        return None
    return f"/api/guest/attachments/{m.group(2)}"


_TASK_ATTACHMENT_URL = re.compile(
    r"(?:https?://[^\s/)\"'<>]+)?/api/tasks/(\d+)/attachments/([A-Za-z0-9._\-%]+)"
    r"(\?[^\s)\"'<>]*)?")


def _rewrite_body(body: str, tn: int) -> str:
    """Strip card/trailer markers; point THIS task's attachment links at the
    guest route and blank links to any OTHER task's files (they would 401 and
    would name a task the guest has no business knowing about)."""
    body = _MARKER_LINE.sub("", body or "")

    def sub(m: re.Match) -> str:
        if int(m.group(1)) != tn:
            return "(unavailable)"
        return f"/api/guest/attachments/{m.group(2)}"

    return _TASK_ATTACHMENT_URL.sub(sub, body).strip()


def _display_name(name: str) -> str:
    """Never hand a guest an address: an email-shaped name becomes its
    local part."""
    name = (name or "").strip()
    return name.split("@", 1)[0] if "@" in name else name


def _project(rows: list[dict], tn: int, viewer: str, store) -> list[dict]:
    from .tasks import _project_message
    out: list[dict] = []
    for r in rows:
        if (r.get("kind") or "message") != "message":
            continue  # drafts, tool calls, cards, progress: never to a guest
        try:
            m = _project_message(r, viewer_email=viewer, store=store)
        except Exception:  # noqa: BLE001
            continue
        human = bool(m.get("is_participant") or msg_is_owner(m))
        atts = []
        for a in (m.get("attachments") or []):
            u = _guest_url(str(a.get("url") or ""), tn)
            if u:
                atts.append({"name": a.get("name") or "", "url": u})
        out.append({
            "id": m.get("id"),
            "role": "person" if human else "assistant",
            "name": _display_name(m.get("author_name") or "") if human else "",
            "body": _rewrite_body(m.get("body") or "", tn),
            "created_at": m.get("created_at"),
            "attachments": atts,
        })
    return out


@router.get("/api/guest/task")
def guest_task(request: Request):
    store = _store(request)
    if not gl.enabled(store):
        return _off()
    try:
        ident = gl.session_ident(store, request.session)
    except gl.GuestLinkError as e:
        return _err(e)
    tn = ident["task_number"]
    base = _base(store)
    task = base.get_task(tn)
    if not task:
        return JSONResponse({"error": "not_found"}, status_code=404)
    rows = base.list_vulcan_messages(tn, since_id=0)
    # A guest sees the shared conversation, never a member's private card.
    from .tasks import visible_rows
    rows = visible_rows(rows, (ident.get("email") or "") if isinstance(ident, dict) else "")
    try:
        from ..org_settings import assistant_name
        assistant = assistant_name()
    except Exception:  # noqa: BLE001
        assistant = "Assistant"
    owner = (task.get("owner_email") or "").strip().lower()
    try:
        from .tasks import _author_display_name
        owner_name = _author_display_name(owner, base) if owner else ""
    except Exception:  # noqa: BLE001
        owner_name = ""
    return JSONResponse({
        "task_number": tn,
        "title": _task_title(task, tn),
        "shared_by": _display_name(owner_name or owner),
        "viewer": ident["email"],
        "assistant_name": assistant,
        "read_only": True,
        "messages": _project(rows, tn, ident["email"], base),
    }, headers={"Cache-Control": "no-store"})


@router.api_route("/api/guest/attachments/{filename}", methods=["GET", "HEAD"])
def guest_attachment(filename: str, request: Request):
    from .api import (_ATTACHMENT_CTYPE_OVERRIDES, _attachment_file,
                      _attachment_unavailable_page, _is_browser_navigation)

    # A guest tapping a file link in a browser tab gets a Neo page, never raw
    # JSON. fetch()/<img>/HEAD keep the JSON bodies unchanged.
    nav = _is_browser_navigation(request)

    def _page_or(resp):
        if nav:
            return _attachment_unavailable_page(request, None,
                                                status_code=resp.status_code)
        return resp

    store = _store(request)
    if not gl.enabled(store):
        return _page_or(_off())
    try:
        ident = gl.session_ident(store, request.session)
    except gl.GuestLinkError as e:
        return _page_or(_err(e))
    task = _base(store).get_task(ident["task_number"])
    if not task:
        return _page_or(JSONResponse({"error": "not_found"}, status_code=404))
    fname = urllib.parse.unquote(filename)
    target = _attachment_file(task, fname)
    if target is None:
        return _page_or(JSONResponse({"error": "not_found"}, status_code=404))
    ext = target.suffix.lower()
    ctype = _ATTACHMENT_CTYPE_OVERRIDES.get(ext) or (
        mimetypes.guess_type(target.name)[0] or "application/octet-stream")
    download = request.query_params.get("download") in ("1", "true", "yes")
    headers = {
        "Cache-Control": "private, no-store",
        "Content-Disposition": f'{"attachment" if download else "inline"}; filename="{target.name}"',
        # An attachment is the owner's content, not the guest's app: never let
        # an HTML/SVG file script against this origin from a guest session.
        "Content-Security-Policy": "sandbox",
        "X-Content-Type-Options": "nosniff",
    }
    return target.response(media_type=ctype, headers=headers)


# ---------------------------------------------------------------------------
# owner: revoke a guest link without unsharing
# ---------------------------------------------------------------------------
@router.delete("/api/tasks/{task_number}/participants/{email}/guest-link")
def owner_revoke(task_number: int, email: str, request: Request):
    store = _store(request)
    if not gl.enabled(store):
        return _off()
    from .api import _can_access, _only_owner_manages_participants, _unauth
    from .auth import _user_from_session
    if not _user_from_session(request):
        return _unauth()
    task = _base(store).get_task(task_number)
    if not task or not _can_access(task, request):
        return JSONResponse({"error": "not_found"}, status_code=404)
    denied = _only_owner_manages_participants(task, request)
    if denied is not None:
        return denied
    n = gl.revoke(store, task_number, email)
    return JSONResponse({"ok": True, "revoked": n})


def register_router(app) -> None:
    app.include_router(router)
