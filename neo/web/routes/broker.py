"""Local-only draft broker — from-the-owner mailbox drafting for agent runs.

WHY THIS EXISTS: agent sessions run unprivileged
(user ``echo``) and cannot read non-primary teammates' per-user tokens under
<creds dir>/users/. Falling back to the DEFAULT
Graph client would create the draft inside the PRIMARY user's mailbox,
putting one person's draft content in another person's
Drafts folder and breaking send-as-user (a draft id only resolves in the
mailbox that created it). The web app runs as root, so it CAN read every user's
own token: this endpoint creates/updates the reply draft in the TASK OWNER's
own mailbox, with the mailbox resolved server-side from the task row — the
caller can never choose whose mailbox is used.

SECURITY: strictly loopback. Public traffic arrives via Caddy, which always
stamps X-Forwarded-* onto proxied requests — any request carrying those
headers (or from a non-loopback peer) gets a 404, so the route is invisible
from outside the box. Capability is deliberately narrow: draft-only (never
send), bound to an existing task's owner, returns only the draft envelope.
"""
from __future__ import annotations


def _neo_oc():
    """org_config, importable from both the repo root and neo/core on sys.path
    (deployment identity: owner, mailbox, domains, public URL)."""
    from neo.core import org_config
    return org_config

import json
import logging
import os
from neo.core.config import setting
import sys
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

log = logging.getLogger("neo.web.broker")

# Repo-relative paths (never hardcode an install path — worktrees, alternate
# checkouts, and other orgs' installs all break on it). These once landed
# INSIDE the module docstring, so the path helper raised NameError
# and every inbox-reply draft 500'd; the first test of this route caught it.
_REPO_DIR = str(Path(__file__).resolve().parents[3])

router = APIRouter()

def _echo_cc() -> str:
    """Neo's own mailbox on THIS deployment (org_config.assistant_mailbox:
    env > org_kv > the original deployment's address only on a migrated
    install). '' = none configured, and then nothing is cc'd."""
    try:
        from neo.core import org_config as _oc
        return _oc.assistant_mailbox()
    except Exception:  # noqa: BLE001 — org settings unreadable: env or none
        return (setting("EMAIL_ADDRESSES") or "").split(",")[0].strip()


ECHO_CC = _echo_cc()  # import-time snapshot, kept for importers of the name


def _is_local(request: Request) -> bool:
    host = (request.client.host if request.client else "") or ""
    if host not in ("127.0.0.1", "::1"):
        return False
    # Caddy (and any sane proxy) stamps these on forwarded traffic; their
    # presence means the request originated outside the loopback.
    for h in ("x-forwarded-for", "x-forwarded-host", "x-real-ip", "forwarded"):
        if request.headers.get(h):
            return False
    return True


_SUPER_ROLES = ("super_admin", "owner")


async def _signed_internal_json(request: Request):
    """The JSON body of a call from ANOTHER NEO SERVICE, or None to refuse.

    ``_is_local`` alone admits every turn pool account and every app sandbox
    (they all reach 127.0.0.1 with no forwarded headers). The Slack routes
    below arm sends, so the caller must also prove it holds the service
    secret (neo.core.internal_auth).
    """
    from neo.core import internal_auth as _ia  # noqa: WPS433

    raw = await request.body()
    path = str(request.url.path)
    if not _ia.verify(request.headers.get(_ia.HEADER), path, raw):
        log.warning("internal call REFUSED (unsigned or bad signature): %s", path)
        return None
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except Exception:  # noqa: BLE001
        payload = {}
    return payload if isinstance(payload, dict) else {}


def _may_act_on_task(base, task: dict, email: str) -> bool:
    """Owner of the task, someone it is shared with, or the primary user on a
    legacy owner-less row: the same people the web Send button admits."""
    e = (email or "").strip().lower()
    owner = (task.get("owner_email") or "").strip().lower()
    if not e:
        return False
    if owner:
        if owner == e:
            return True
        try:
            return bool(base.task_shared_with(task.get("task_number"), e))
        except Exception:  # noqa: BLE001 — unreadable share table: refuse
            return False
    try:
        primary = (_neo_oc().primary_user_email() or "").strip().lower()
    except Exception:  # noqa: BLE001
        primary = ""
    return bool(primary) and e == primary


def _is_super(base, email: str | None) -> bool:
    if not email:
        return False
    try:
        row = base.get_user(email)
        return bool(row and str(row.get("role") or "").lower() in _SUPER_ROLES)
    except Exception:  # noqa: BLE001
        return False


def _audit(base, event: str, *, task_number=None, requester=None, detail: str = "") -> None:
    try:
        base.log_turn_audit(event, task_number=task_number, requester=requester, detail=detail)
    except Exception:  # noqa: BLE001 — an audit must never fail the request
        pass


def turn_principal(request: Request, base, claimed_task: int | None):
    """Who is calling, by the TOKEN the host minted for the turn.

    Returns ``(principal, None)`` or ``(None, JSONResponse)``. The task the
    caller names must be the token's task; a super admin may name another
    (audited as ``cross_task``). No token, a bad one, or a mismatch is a
    403 with an audit row — never a fallback to "whatever the body says".
    ECHO_TURN_TOKEN_ENFORCE=0 downgrades a MISSING token to
    an audited warning for a staged rollout; a present-but-wrong token is
    always refused.
    """
    from neo.core import turn_principal as _tp  # noqa: WPS433

    raw = (request.headers.get(_tp.HEADER) or request.headers.get(_tp.LEGACY_HEADER) or "").strip()
    path = str(getattr(getattr(request, "url", None), "path", "") or "")
    enforce = (setting("TURN_TOKEN_ENFORCE", "1").strip().lower()
               not in ("0", "off", "false", "no"))
    if not raw:
        _audit(base, "turn_token_missing", task_number=claimed_task,
               detail=path)
        if enforce:
            return None, JSONResponse({"ok": False, "error": "turn_token_required"}, status_code=403)
        return {"task_number": claimed_task, "requester": None, "unverified": True}, None
    p, why = _tp.check(raw)
    if not p:
        # ``reason`` (expired | bad_signature | malformed) says WHICH, so a
        # refusal is diagnosable from the audit row and the caller's error
        # alone (typically an expired token a
        # detached job carried past its 6h life).
        _audit(base, "turn_token_invalid", task_number=claimed_task,
               detail=f"{path} reason={why}")
        return None, JSONResponse({"ok": False, "error": "turn_token_invalid",
                                   "reason": why}, status_code=403)
    from neo.core import removed_members  # noqa: WPS433
    if removed_members.refused(base, p.get("requester")):
        _audit(base, "requester_removed", task_number=claimed_task,
               requester=p.get("requester"), detail=path)
        return None, JSONResponse({"ok": False, "error": "requester_removed"}, status_code=403)
    if claimed_task is not None and int(claimed_task) != int(p["task_number"]):
        if _is_super(base, p.get("requester")):
            _audit(base, "cross_task", task_number=claimed_task, requester=p.get("requester"),
                   detail=f"token task {p['task_number']} -> {claimed_task} {path}")
            return {**p, "cross_task": True}, None
        _audit(base, "task_mismatch", task_number=claimed_task, requester=p.get("requester"),
               detail=f"token task {p['task_number']} {path}")
        return None, JSONResponse({"ok": False, "error": "task_mismatch"}, status_code=403)
    return p, None


def _resolve_task(store, payload: dict) -> dict | None:
    tn = payload.get("task_number")
    if isinstance(tn, int) or (isinstance(tn, str) and str(tn).isdigit()):
        return store.get_task(int(tn))
    ws = str(payload.get("workspace") or "").strip().rstrip("/")
    name = os.path.basename(ws)
    if not name.startswith("thread-"):
        return None
    ts = name[len("thread-"):]
    # Workspace dirs encode the thread_ts with '.' -> '_' (Slack ts); web ids
    # carry no dots so both candidates are tried.
    for cand in (ts, ts.replace("_", ".")):
        t = store.get_task_by_thread_ts(cand)
        if t:
            return t
    return None


def _addrs(msg: dict, key: str) -> list[str]:
    return [
        a for a in (
            ((r.get("emailAddress") or {}).get("address") or "").strip()
            for r in (msg.get(key) or [])
        ) if a
    ]


@router.post("/internal/broker/inbox-draft")
async def broker_inbox_draft(request: Request):
    """Create or update an email draft in the turn REQUESTER's own mailbox.

    Body (JSON):
      workspace | task_number  — identifies the task (the mailbox is the token's requester)
      update_draft_id          — PATCH an existing draft instead of creating
      message_id               — Graph id to true-reply to (reply-all default)
      to / subject             — for a NEW message when there is no message_id
      body                     — plain-text body (markdown links allowed)
    """
    if not _is_local(request):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    task = _resolve_task(base, payload)
    if not task:
        return JSONResponse({"ok": False, "error": "task_not_found"}, status_code=404)
    # The turn's token decides whose task this is — not the body.
    _principal, err = turn_principal(request, base, int(task.get("task_number")))
    if err is not None:
        return err

    # WHOSE MAILBOX: the turn's requester (multi-user phase 2). It used to be
    # the task owner, so a member's reply drafted in a shared thread landed in
    # the owner's Outlook. A token with no requester is the owner only on a
    # solo task; on a shared one it is refused. An unverified call (token
    # enforcement off) keeps the owner, as before.
    owner = (_principal.get("requester") or "").strip().lower()
    if not owner and not _principal.get("unverified"):
        from neo.web.turn_auth import requesterless_identity  # noqa: WPS433
        owner = requesterless_identity(base, int(task.get("task_number"))) or ""
        if not owner:
            _audit(base, "broker_requester_unknown",
                   task_number=task.get("task_number"), detail="inbox-draft")
            return JSONResponse({"ok": False, "error": "requester_unknown"}, status_code=403)
    if not owner:
        primary = _neo_oc().primary_user_email().strip().lower()
        owner = (task.get("owner_email") or "").strip().lower() or primary

    from neo.core import connections  # type: ignore
    from neo.domain import ms_graph  # type: ignore

    try:
        tp = connections.token_path(owner, "ms_graph")
    except Exception:  # noqa: BLE001
        tp = None
    if tp is None or not tp.exists():
        # The owner has no connected M365 mailbox — the caller falls back to
        # the echo@ compose path (synthetic draft id, send_as "echo").
        return JSONResponse({"ok": False, "error": "no_connection", "owner": owner})

    body = str(payload.get("body") or "")
    update_id = str(payload.get("update_draft_id") or "").strip()

    from neo.domain import email_addressing  # type: ignore
    cc_echo = email_addressing.cc_echo_enabled(owner, store=base)
    # PER-USER FOOTER: the owner's "m365" footer
    # goes on the Outlook draft itself, so what they see in Outlook is what
    # sends. Idempotent — an update whose body already carries it (the live
    # mirror round-trips the draft body into the card) is left alone.
    from neo.domain import email_footer  # type: ignore
    footer = email_footer.get_footer(owner, "m365", store=base)
    body_is_html = False
    if body and footer:
        from neo.domain.ms_graph import _looks_like_html, plain_to_html  # type: ignore
        body = email_footer.apply_footer(
            body if _looks_like_html(body) else plain_to_html(body), footer,
        )
        body_is_html = True

    def _work() -> dict[str, Any]:
        g = ms_graph.GraphClient(token_path=str(tp))
        if update_id:
            kwargs: dict[str, Any] = (
                {"body": body, "body_is_html": True} if body and body_is_html
                else {"body": body} if body else {})
            for k in ("subject", "to", "cc"):
                if payload.get(k) is not None:
                    kwargs[k] = payload[k]
            if kwargs:
                g.update_draft(update_id, **kwargs)
            d = g.get_mail(update_id)
            did = update_id
        else:
            mid = str(payload.get("message_id") or "").strip()
            if mid:
                d = g.create_draft(in_reply_to=mid, body=body,
                                   **({"body_is_html": True} if body_is_html else {}))
            else:
                to = payload.get("to") or []
                if not to:
                    raise ValueError("new draft needs message_id or to")
                d = g.create_draft(
                    to=to, subject=str(payload.get("subject") or ""), body=body,
                    cc=(payload.get("cc") or None),
                    **({"body_is_html": True} if body_is_html else {}),
                )
            did = d.get("id") or ""
            if not did:
                raise RuntimeError("create_draft returned no id")
            d = g.get_mail(did)
            # Keep Neo cc'd so inbound monitoring follows the thread — but
            # ONLY for an owner who asked for that (``email_cc_echo``, OFF by
            # default). Unconditional cc put a bot address on
            # every human thread Neo drafted into.
            to_l = [a.lower() for a in _addrs(d, "toRecipients")]
            cc_l = [a.lower() for a in _addrs(d, "ccRecipients")]
            echo_cc = _echo_cc().lower()
            if cc_echo and echo_cc and echo_cc not in to_l and echo_cc not in cc_l:
                g.update_draft(did, cc=_addrs(d, "ccRecipients") + [echo_cc])
                d = g.get_mail(did)
        return {
            "ok": True,
            "draft_id": did,
            "owner": owner,
            "subject": d.get("subject") or "",
            "to": _addrs(d, "toRecipients"),
            "cc": _addrs(d, "ccRecipients"),
        }

    import asyncio
    try:
        out = await asyncio.to_thread(_work)
    except Exception as e:  # noqa: BLE001
        log.warning("broker inbox-draft failed task=%s owner=%s err=%s",
                    task.get("task_number"), owner, e)
        return JSONResponse({"ok": False, "error": f"graph_failed: {e}"},
                            status_code=502)
    return JSONResponse(out)


@router.post("/internal/slack/card-action")
async def slack_card_action(request: Request):
    """Dispatch a card a human tapped in SLACK (D2/S4).

    Body (JSON): ``task_number``, ``draft_id``, ``slack_user_id``, ``shown``
    (the mark of the card Slack drew). A turn can rewrite the card or swap its
    file after the message was posted. A tap whose mark is another one, or that
    has none, sends nothing, and the card is posted again as it is now.

    WHY THIS IS A ROUTE AND NOT A FUNCTION CALL. The Slack process runs as
    ``echo`` and deliberately cannot read per-user provider tokens; the web app
    runs as root and can. Same reason the inbox-draft broker above exists.

    WHY THE CALLER DOES NOT NAME THE HUMAN. The identity that arms the send
    is resolved HERE, from the Slack user id Slack itself stamped on the
    interaction payload — the caller passes an id, never an email, so a
    loopback caller cannot choose whose authority to send with (G1: the HOST
    verifies the human; nothing the model emits reaches ``armed_by``). An
    unresolvable Slack user is a 403, not a fallback to the task owner.

    The dispatch is ``_send_task_draft`` — the exact function, and the exact
    arming rule, behind the web Send button.
    """
    if not _is_local(request):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    payload = await _signed_internal_json(request)
    if payload is None:
        return JSONResponse({"ok": False, "error": "unsigned_internal_call"},
                            status_code=403)
    try:
        tn = int(payload.get("task_number"))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "bad_task"}, status_code=400)
    draft_id = str(payload.get("draft_id") or "").strip()
    slack_uid = str(payload.get("slack_user_id") or "").strip()
    if not (draft_id and slack_uid):
        return JSONResponse({"ok": False, "error": "bad_request"}, status_code=400)

    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(tn)
    if not task:
        return JSONResponse({"ok": False, "error": "task_not_found"},
                            status_code=404)

    email = None
    try:
        from neo.core import identity  # type: ignore

        email = identity.resolve_identity(slack_user_id=slack_uid, store=base)
    except Exception as e:  # noqa: BLE001 — unresolvable ⇒ refuse, never guess
        log.warning("slack card-action identity resolve failed uid=%s err=%s",
                    slack_uid, e)
    if not email:
        log.warning("slack card-action REFUSED: unresolvable slack uid=%s task=%s",
                    slack_uid, tn)
        return JSONResponse({"ok": False, "error": "unknown_user"}, status_code=403)
    if not _may_act_on_task(base, task, email):
        log.warning("slack card-action REFUSED: %s may not act on task %s", email, tn)
        return JSONResponse({"ok": False, "error": "not_permitted"}, status_code=403)

    import asyncio

    from .. import card_seen
    from .api import _guest_refusal
    from .tasks import (
        _card_meta, _send_task_draft, card_audience_refusal, planned_not_sent, post_cards_to_slack,
    )

    def _no(status: int, error: str, detail: str):
        log.warning("slack card-action REFUSED: %s task=%s draft=%s by=%s", error, tn, draft_id, email)
        return JSONResponse({"ok": False, "error": error, "detail": detail, "approved_by": email},
                            status_code=status)

    # The same three questions the Send button in the app is asked.
    guest = _guest_refusal(base, email)
    if guest is not None:
        return guest
    row = base.get_vulcan_draft(tn, draft_id)
    if not row:
        return _no(404, "draft_not_found", "This draft is gone.")
    if card_audience_refusal(row, email):
        return _no(403, "not_card_audience", "This card is waiting for someone else.")
    meta = _card_meta(row)
    if (not meta.get("sent")            # one that went says so, whatever it shows now
            and str(payload.get("shown") or "") != card_seen.digest(dict(task), row, email)):
        again = await asyncio.to_thread(
            post_cards_to_slack, base, dict(task), [("draft", {**meta, "draft_id": draft_id})],
            drawn_for=email)
        return _no(409, "card_changed", "Nothing was sent. The draft is not the one this message "
                                        "shows. " + ("It is posted again below as it is now." if again
                                                     else "Open it in the app, look at it and press Send there."))

    try:
        # The send is held to this row, also when it changes on the way there.
        outcome = await asyncio.to_thread(
            _send_task_draft, store=base, task=dict(task),
            draft_id=draft_id, sender_email=email,
            approved=card_seen.approval(dict(task), row, email),
        )
        outcome = planned_not_sent(base, tn, draft_id, outcome)
    except Exception as e:  # noqa: BLE001
        log.warning("slack card-action dispatch failed task=%s draft=%s err=%s",
                    tn, draft_id, e)
        return JSONResponse({"ok": False, "error": "send_failed",
                             "detail": str(e)}, status_code=502)
    if "error" in outcome:
        return JSONResponse(
            {"ok": False, "approved_by": email, **outcome},
            status_code=int(outcome.get("status") or 400),
        )
    log.info("slack card-action: task=%s draft=%s armed_by=%s", tn, draft_id, email)
    return JSONResponse({"ok": True, "approved_by": email, **outcome})


@router.post("/internal/slack/freetext-approval")
async def slack_freetext_approval(request: Request):
    """"Yes, send it" typed in SLACK finds the pending card, and sends nothing.

    A typed message is no proof of a person there: a turn that holds the
    person's Slack key can post one in their name. So this answers with the
    card itself, and its Send button is what sends (``slack_card_action``).
    The web composer, whose author is signed in, keeps the typed shortcut.

    Returns ``{"ok": False, "needs_button": True, "draft_id", "text", "blocks"}``
    when the message approves exactly one pending card, else ``{"ok": False,
    "reason": ...}``, and the caller runs the ordinary turn.
    """
    if not _is_local(request):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    payload = await _signed_internal_json(request)
    if payload is None:
        return JSONResponse({"ok": False, "error": "unsigned_internal_call"},
                            status_code=403)
    try:
        tn = int(payload.get("task_number"))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "bad_task"}, status_code=400)
    body = str(payload.get("body") or "")
    slack_uid = str(payload.get("slack_user_id") or "").strip()
    if not (body.strip() and slack_uid):
        return JSONResponse({"ok": False, "error": "bad_request"}, status_code=400)

    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(tn)
    if not task:
        return JSONResponse({"ok": False, "error": "task_not_found"},
                            status_code=404)

    email = None
    try:
        from neo.core import identity  # type: ignore

        email = identity.resolve_identity(slack_user_id=slack_uid, store=base)
    except Exception:  # noqa: BLE001
        email = None
    if not email:
        # Not a refusal to surface: an unidentifiable human simply does not
        # get the shortcut, and their message takes the ordinary turn.
        return JSONResponse({"ok": False, "reason": "unknown_user"})
    if not _may_act_on_task(base, task, email):
        return JSONResponse({"ok": False, "reason": "not_permitted"})

    from .tasks import freetext_card

    import asyncio
    try:
        card = await asyncio.to_thread(
            freetext_card, store=base, task=dict(task), body=body, armed_by=email)
    except Exception as e:  # noqa: BLE001 — never block the ordinary turn
        log.warning("slack freetext-approval failed task=%s err=%s", tn, e)
        return JSONResponse({"ok": False, "reason": "error"})
    if not card:
        return JSONResponse({"ok": False, "reason": "no_match"})
    log.info("slack freetext-approval: task=%s draft=%s shown with its button",
             tn, card["draft_id"])
    return JSONResponse({"ok": False, "needs_button": True, **card})


def register_router(app) -> None:
    app.include_router(router)
