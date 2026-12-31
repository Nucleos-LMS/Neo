"""The sensitivity gate on an app's outbound path (D2/S5) — the provider-free
half; each app's capability module supplies the rest.

Neo runs on the DATA OWNER's connections: when someone other than the owner
asks in an app conversation, the drafted reply is screened before it reaches
the conversation (``neo.core.gate.evaluate`` — block / hold /
redact-and-share). This module owns the parts that are the same for every app:

  * :func:`screen` — the verdict for one piece of text, with the owner /
    org-member questions answered from the STORE (no live provider call: the
    daemon has no provider client, and the answer must not depend on a network
    hop at delivery time).
  * :func:`hold_and_notify` — park the held reply as a pending approval (the
    one release path: ``/approve|/deny`` → the approval poller) and hand the
    owner an approval card. HOW the card looks, WHO to send it to and HOW it
    is sent are the app's (injected by its capability module); the surface
    tag is derived from the slug (``<slug>_gate``).

Beats are screened too, per beat: for an org member
that is a pure redaction; only an external stranger's beat reaches the
classifier.
"""
from __future__ import annotations

import logging
import time
import uuid
from typing import Any, Callable, Iterable, Optional

from neo.core.config import setting

log = logging.getLogger("neo.outbound_gate")


def enabled() -> bool:
    """Read per call so a flip needs no restart."""
    return setting("SENSITIVITY_GATE", "1") != "0"


def is_owner(task: dict, requester_email: Optional[str]) -> bool:
    """Is the human asking THIS turn the task's data owner? Fail CLOSED: an
    unresolved requester is not the owner."""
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
    Never raises — ``gate.evaluate`` already fails SAFE to 'hold'.
    """
    if not enabled() or is_owner(task, requester_email):
        return None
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
            requester=requester_email, store=store,
        )
    except Exception:  # noqa: BLE001 — evaluate already fails safe; belt
        log.warning("sensitivity screen failed task=%s",
                    task.get("task_number"), exc_info=True)
        return None


def surface(slug: str) -> str:
    """The ``pending_approvals.surface`` tag for holds made on ``slug``."""
    return f"{slug}_gate"


def hold_and_notify(
    store, task: dict, *, slug: str, channel: str, thread_ts: str,
    requester_email: Optional[str], request_text: str, held_reply: str,
    build_card: Callable[..., dict],
    owner_targets: Callable[[Any, str], Iterable[str]],
    deliver: Callable[..., Any],
) -> bool:
    """Park a held reply and send the owner the approval card.

    ``build_card(requester_id, channel_id, request_text, held_preview,
    approve_url, deny_url)`` → ``{"text", "blocks"}`` in the app's format;
    ``owner_targets(store, owner_email)`` → where to send it;
    ``deliver(channel=, text=, blocks=, armed_by=, task_number=,
    payload_ref=)`` → the app's outbound door.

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
            now=int(time.time()), surface=surface(slug),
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
        card = build_card(
            requester_id=(requester_email or "someone"), channel_id=channel,
            request_text=request_text or "", held_preview=held_reply or "",
            approve_url=approve_url, deny_url=deny_url,
        )
    except Exception:  # noqa: BLE001 — parked but un-notified is recoverable
        log.warning("gate hold: approval card build failed req=%s", request_id,
                    exc_info=True)
        return True

    for oid in owner_targets(store, owner):
        try:
            deliver(
                channel=oid, text=card["text"], blocks=card["blocks"],
                armed_by=requester_email, task_number=tn,
                payload_ref=request_id,
            )
        except Exception:  # noqa: BLE001
            log.warning("gate hold: owner notify failed oid=%s req=%s",
                        oid, request_id, exc_info=True)
    return True
