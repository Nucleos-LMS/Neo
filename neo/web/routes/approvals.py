"""The web app approve/deny endpoint — the universal backend for the sensitivity
gate's magic-links (Phase 3).

Every delivery channel (Slack buttons, Teams card, SMS link, email link)
points Approve/Deny at GET /approve/{token} and /deny/{token} here. The GET
only renders a confirm page (link scanners pre-fetch GETs); its POST verifies
the signed token, flips the matching pending_approvals row in the SHARED
state.db, and render a tiny confirmation page. The Slack channel approval-poller
then posts the released reply (or a refusal) into the original thread.

The link alone decides nothing. It travels by mail and chat, and Neo's turns
read both, so whoever holds it must also be signed in as the person who was
asked (``_not_theirs``). Re-clicking a resolved link is a harmless no-op
("already handled").
"""
from __future__ import annotations

import html
import logging
import os
import re
import time
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from neo.core import paths as _neo_paths  # instance layout (NEO_DATA)

log = logging.getLogger("neo.web.approvals")
router = APIRouter()


def _approval_modules():
    from neo.core import approvals  # noqa: WPS433
    from neo.core.storage import Store  # noqa: WPS433
    return approvals, Store


def _store(Store):
    db = _neo_paths.state_db_path()
    return Store.system(Path(db), reason="approvals route base store (scoped per request)")


def _page(title: str, body: str, color: str = "#15803d") -> HTMLResponse:
    return HTMLResponse(
        f"""<!doctype html><html><head><title>{html.escape(title)}</title>
<style>body{{font-family:system-ui;max-width:560px;margin:4rem auto;padding:0 1rem;
line-height:1.5;text-align:center}}h1{{color:{color}}}</style></head>
<body><h1>{html.escape(title)}</h1><p>{html.escape(body)}</p><p>You can close this tab.</p></body></html>"""
    )


_SLACK_ID = re.compile(r"[UW][A-Z0-9]{7,}")


def _one_is_gone(store, *people) -> bool:
    """Was the approver or the asker removed since? Addresses or Slack ids;
    any other name (an old owner name, a display name) says nothing."""
    from neo.core import identity
    from neo.web import draft_gate
    for who in {str(p or "").strip() for p in people} - {""}:
        if "@" in who:
            gone = draft_gate.removed(store, who.lower())
        elif _SLACK_ID.fullmatch(who):
            # By their address of today: they may have been invited again.
            email = identity.resolve_identity(slack_user_id=who, store=store) or ""
            gone = (draft_gate.removed(store, email)
                    or draft_gate.removed_slack(store, who, email))
        else:
            continue
        if gone:
            return True
    return False


def _handled_page(status: str) -> HTMLResponse:
    if status == "closed":
        return _gone_page()
    return _page("Already handled", f"This request was already {status}.", "#6b7280")


def _gone_page() -> HTMLResponse:
    return _page("Not possible any more",
                 "Somebody in this request is no longer a member here, so Neo sends nothing.",
                 "#b91c1c")


def _not_theirs(request: Request, store, request_id: str, path: str):
    """None for the signed-in person this was put to; else what to answer."""
    user = request.session.get("user") if "session" in request.scope else None
    user = user if isinstance(user, dict) else {}
    email = str(user.get("email") or "").strip().lower()
    if not email or user.get("_turn_token") is not None:
        return RedirectResponse("/login?next=" + quote(path, safe=""), status_code=303)
    rec = store.get_pending_approval(request_id)
    asked = str((rec or {}).get("owner_id") or "").strip()
    if rec is None:
        rec = store.get_pending_email_send(request_id)
        if rec is None:
            return _page("Not found", "That request no longer exists.", "#b91c1c")
        asked = str(rec.get("owner") or "").strip()
    from neo.core import identity
    named = "@" in asked        # a Slack id is only ever an admin's (every owner gets the link)
    if not named:
        asked = (identity.resolve_identity(slack_user_id=asked, store=store) or "") if asked else ""
    mine = False
    if asked:
        def person(who: str) -> str:            # one person, several addresses
            return (identity.resolve_identity(email=who, store=store) or who).strip().lower()
        mine = person(asked) == person(email)
    if not mine and not named:
        from neo.domain import org_people
        mine = org_people.is_super_admin_email(email)
    if mine:
        return None
    return _page("Not yours to answer", "Sign in to Neo as the person who was asked.", "#b91c1c")


def _resolve(token: str, decision: str, request: Request) -> HTMLResponse:
    approvals, Store = _approval_modules()
    request_id = approvals.verify_token(token)
    if not request_id:
        return _page("Link invalid or expired", "This approval link is no longer valid.", "#b91c1c")
    store = _store(Store)
    no = _not_theirs(request, store, request_id, request.url.path)
    if no is not None:
        return no
    now = int(time.time())

    # Two parallel approval queues share this magic-link endpoint:
    #   - pending_approvals     — sensitivity-gate replies
    #   - pending_email_sends   — outbound email drafts (request_id is
    #                             namespaced "emailsend-…", so no collision)
    rec = store.get_pending_approval(request_id)
    if rec is not None:
        if rec["status"] != "pending":
            return _handled_page(rec["status"])
        if decision == "approved" and _one_is_gone(
                store, rec["owner_id"], rec["requester_id"]):
            return _gone_page()
        flipped = store.resolve_pending_approval(request_id, decision, resolved_by="link", now=now)
        if not flipped:
            return _page("Already handled", "This request was just resolved elsewhere.", "#6b7280")
        if decision == "approved":
            return _page("Approved \u2713", "Neo will now post the reply in the thread.")
        return _page("Denied", "Neo will not share that. The requester is being told.", "#b91c1c")

    erec = store.get_pending_email_send(request_id)
    if erec is None:
        return _page("Not found", "That request no longer exists.", "#b91c1c")
    if erec["status"] != "pending":
        return _page("Already handled", f"This request was already {erec['status']}.", "#6b7280")
    if decision == "approved" and _one_is_gone(store, erec["owner"], erec["requester"]):
        return _gone_page()
    flipped = store.resolve_pending_email_send(request_id, decision, resolved_by="link", now=now)
    if not flipped:
        return _page("Already handled", "This request was just resolved elsewhere.", "#6b7280")
    if decision == "approved":
        return _page("Approved \u2713", "Neo will send the email and confirm in the thread.")
    return _page("Denied", "Neo will not send that email.", "#b91c1c")


def _confirm(token: str, decision: str, request: Request) -> HTMLResponse:
    """The GET side of a magic link: a confirm page and NOTHING else.

    The GET used to flip the row, so a mail link
    scanner (Safe Links, Mimecast, Slack's unfurler) that pre-fetches every
    URL in a message approved sends with no human. A GET now only checks the
    token and shows one button; the POST it submits is what acts."""
    approvals, Store = _approval_modules()
    request_id = approvals.verify_token(token)
    if not request_id:
        return _page("Link invalid or expired", "This approval link is no longer valid.", "#b91c1c")
    no = _not_theirs(request, _store(Store), request_id, request.url.path)
    if no is not None:
        return no
    verb = "Approve" if decision == "approved" else "Deny"
    color = "#15803d" if decision == "approved" else "#b91c1c"
    path = ("/approve/" if decision == "approved" else "/deny/") + token
    return HTMLResponse(
        f"""<!doctype html><html><head><title>{verb} this request?</title>
<meta name="robots" content="noindex">
<style>body{{font-family:system-ui;max-width:560px;margin:4rem auto;padding:0 1rem;
line-height:1.5;text-align:center}}h1{{color:{color}}}button{{font-size:1.1rem;
padding:.6rem 1.6rem;border:0;border-radius:8px;background:{color};color:#fff;
cursor:pointer}}</style></head>
<body><h1>{verb} this request?</h1>
<p>Nothing has happened yet. Tap the button to confirm.</p>
<form method="post" action="{html.escape(path, quote=True)}">
<button type="submit">{verb}</button></form></body></html>"""
    )


@router.get("/approve/{token}", response_class=HTMLResponse)
def approve_confirm(token: str, request: Request):
    return _confirm(token, "approved", request)


@router.get("/deny/{token}", response_class=HTMLResponse)
def deny_confirm(token: str, request: Request):
    return _confirm(token, "denied", request)


@router.post("/approve/{token}", response_class=HTMLResponse)
def approve(token: str, request: Request):
    return _resolve(token, "approved", request)


@router.post("/deny/{token}", response_class=HTMLResponse)
def deny(token: str, request: Request):
    return _resolve(token, "denied", request)


def register_router(app) -> None:
    """Include this router on the FastAPI app (callable form for the
    test_wiring.py harness)."""
    app.include_router(router)
