# FROZEN by Slack S3: the pre-split module, verbatim from the
# deploy before it (the gate's lazy door import is re-pointed at the frozen door, and
# module paths follow the current layout). The parity tests run old vs new;
# never edit this to make one pass.
"""D2/S5 — the sensitivity gate, on the unified Slack path.

Neo's allowlist is open but Neo runs on the DATA OWNER's connections: when
someone other than the owner asks in Slack, the drafted reply is screened
before it reaches the channel (``neo.core.gate.evaluate`` — block / hold /
redact-and-share). That screen lived inside ``bot.py``'s own turn, which is
exactly the code D2/S3 stops running: without this module, flipping
``ECHO_SLACK_UNIFIED`` on would have quietly removed the gate from every
non-owner Slack turn.

Two things it owns:

  * :func:`screen` — the verdict for one piece of text, with the owner /
    org-member questions answered from the STORE rather than from a live
    Slack API call (the daemon has no Slack client, and the answer must not
    depend on a network hop at delivery time).
  * :func:`hold_and_notify_owner` — park the held reply as a pending approval
    and post the owner the same magic-link approval card ``bot.py`` posts, so
    the existing release path (``/approve|/deny`` → the approval poller)
    works unchanged no matter which path screened it.

Beats are screened too, per beat: the super admin's decision is that
streamed working/thinking status goes to EVERYONE, including non-owner
requesters, and the per-beat screen is the accepted cost. For an org member
that is a pure redaction (no model call); only an external stranger's beat
reaches the classifier.
"""
from __future__ import annotations

import logging
import os
from neo.core.config import setting
import time
import uuid
from typing import Any, Optional

log = logging.getLogger("neo.slack_gate")


def enabled() -> bool:
    """Same switch bot.py reads, read per call so a flip needs no restart."""
    return setting("SENSITIVITY_GATE", "1") != "0"


def is_owner(task: dict, requester_email: Optional[str]) -> bool:
    """Is the human asking THIS turn the task's data owner?

    Fail CLOSED: an unresolved requester is not the owner. The legacy path
    asked the same question of a Slack user id against OWNER_USER_IDS; here
    the identity layer has already resolved an email, which is the canonical
    answer (and the one the workspace guard uses).
    """
    owner = (task.get("owner_email") or "").strip().lower()
    req = (requester_email or "").strip().lower()
    return bool(owner and req and owner == req)


def is_org_member(store, requester_email: Optional[str]) -> bool:
    """A colleague (in the users table / allowed by the org's domain rules)
    rather than an external stranger. Fails closed to "not a member"."""
    email = (requester_email or "").strip().lower()
    if not email:
        return False
    base = getattr(store, "_base", store)
    try:
        if base.get_user(email):
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        return bool(base.email_allowed_by_db(email))
    except Exception:  # noqa: BLE001
        return False


def screen(
    store, task: dict, *, requester_email: Optional[str],
    request_text: str, reply: str,
) -> Optional[Any]:
    """The gate's verdict for one piece of text, or None when it does not
    apply (gate off, or the owner is asking — both mean "post as-is").

    Returns a ``gate.GateOutcome``: ``post`` (``reply`` may be redacted),
    ``hold`` (``reply`` is the held draft), ``block`` (``reply`` is None).
    Never raises — a broken screen must not swallow a turn, and
    ``gate.evaluate`` already fails SAFE to 'hold' on a classifier error.
    """
    if not enabled() or is_owner(task, requester_email):
        return None
    try:
        from neo.core.gate import evaluate  # type: ignore
    except Exception:  # noqa: BLE001 — retried once
        try:
            from neo.core.gate import evaluate  # type: ignore
        except Exception:  # noqa: BLE001
            log.warning("sensitivity gate unavailable for task=%s",
                        task.get("task_number"))
            return None
    try:
        return evaluate(
            request_text=request_text or "", reply=reply or "",
            requester_is_owner=False,
            requester_is_member=is_org_member(store, requester_email),
            enabled=True,
        )
    except Exception:  # noqa: BLE001 — evaluate already fails safe; belt
        log.warning("sensitivity screen failed task=%s",
                    task.get("task_number"), exc_info=True)
        return None


def hold_and_notify_owner(
    store, task: dict, *, channel: str, thread_ts: str,
    requester_email: Optional[str], request_text: str, held_reply: str,
) -> bool:
    """Park a held reply and send the owner the approval card.

    Deliberately the SAME shape bot.py's legacy hold uses: a
    ``pending_approvals`` row plus signed approve/deny magic links, so the
    release path (the /approve endpoint flips the row, the approval poller
    posts it into this thread) is identical whichever path held it. A second,
    parallel release mechanism is how a held reply ends up posted twice.

    Returns True when the hold is on record. False means NOTHING was parked —
    the caller must not tell the requester that it was.
    """
    tn = task.get("task_number")
    owner = (task.get("owner_email") or "").strip().lower()
    request_id = uuid.uuid4().hex
    try:
        store.create_pending_approval(
            request_id=request_id, channel_id=channel, thread_ts=thread_ts,
            requester_id=(requester_email or "unknown"),
            owner_id=owner or "owner",
            request_text=request_text or "", held_reply=held_reply or "",
            now=int(time.time()), surface="slack_gate",
            task_number=tn,
        )
    except Exception:  # noqa: BLE001
        log.warning("gate hold: could not park the reply task=%s", tn,
                    exc_info=True)
        return False

    try:
        from neo.core import approvals  # type: ignore

        token = approvals.mint_token(request_id)
        approve_url, deny_url = approvals.approval_urls(token)
        blocks = approvals.slack_approval_blocks(
            requester_id=(requester_email or "someone"), channel_id=channel,
            request_text=request_text or "", held_preview=held_reply or "",
            approve_url=approve_url, deny_url=deny_url,
        )
    except Exception:  # noqa: BLE001 — parked but un-notified is recoverable
        log.warning("gate hold: approval card build failed req=%s", request_id,
                    exc_info=True)
        return True

    from neo.web.tests.frozen_s3 import old_slack_transmit as slack_transmit  # S3 freeze: was neo.core.slack_transmit

    for oid in _owner_dm_targets(store, owner):
        try:
            slack_transmit.post(
                channel=oid, text="Approval needed", blocks=blocks,
                armed_by=requester_email, task_number=tn,
                payload_ref=request_id,
            )
        except Exception:  # noqa: BLE001
            log.warning("gate hold: owner notify failed oid=%s req=%s",
                        oid, request_id, exc_info=True)
    return True


def _owner_dm_targets(store, owner_email: str) -> list[str]:
    """Slack ids to DM the approval card to: the owner's, resolved from their
    email, falling back to the configured owner ids. Empty means the hold is
    on record but nobody was pinged — which is why the caller logs it."""
    out: list[str] = []
    if owner_email:
        try:
            import slack_api  # type: ignore

            uid = slack_api.resolve_user(owner_email)
            if uid:
                out.append(uid)
        except Exception:  # noqa: BLE001
            pass
    if not out:
        env = os.environ.get("ALLOWED_SLACK_USER_IDS", "")
        out = [u.strip() for u in env.split(",") if u.strip()][:1]
    return out
