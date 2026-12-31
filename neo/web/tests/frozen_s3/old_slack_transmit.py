# FROZEN by Slack S3: the pre-split module, verbatim from the
# deploy before it (the gate's lazy door import is re-pointed at the frozen door, and
# module paths follow the current layout). The parity tests run old vs new;
# never edit this to make one pass.
"""D2/S2 — ONE SLACK DOOR. Every byte Neo puts into Slack leaves here.

G4 (``neo/core/transmit.py``) made one choke point for outbound sends, and
``tools/transmit_allowlist.txt`` freezes the legacy call sites that still
transmit directly. Slack's main reply path was on NEITHER list — not because
it was exempt, but because it was invisible: Neo's answer left through Bolt's
injected ``say`` helper, which lives in the installed ``slack_bolt`` package,
outside this repo and therefore outside the promotion gate's file walk. The
seven allowlisted raw-post sites in the Slack bot module were the
*peripheral* ones (the reaper, the pollers, the approval notice); the actual
answer to the actual human was simply not counted.

The same bypass cost a second guard: ``slack_api.post_message`` calls
``env_guard.assert_can_send("slack")``, which refuses to transmit unless
``VULCAN_ENV == "prod"`` (and always under pytest). ``say`` did not — a test
or a staging box could put real bytes in a real channel.

So: one door.

    from neo.core.slack_transmit import post
    post(channel=ch, text=body, thread_ts=ts, armed_by=requester_email,
         task_number=tn)

``armed_by`` is the HOST-resolved human this send is attributable to:

  * a REPLY → the turn's requester (``identity.resolve_identity`` on the Slack
    user id of the message that caused the reply to exist). A plain Slack
    reply is a gated transmit, same as web (owner decision).
  * a CARD send → the human who tapped, exactly as the web route does it.
  * a REAPER / recovery post → the task's stored requester, and if that cannot
    be resolved it posts ANYWAY, unattributed (owner decision: an
    unattributed recovery beats a lost answer). That is ``unarmed="send"``,
    and it is the only non-probe caller allowed to use it.

Nothing the MODEL emits may reach ``armed_by`` (see ``transmit.py``).

SOAK MODE. This module ships gating-but-not-enforcing: ``armed_by`` is
resolved and every send that *would* be refused is logged at ERROR with
``slack-transmit WOULD REFUSE``, then sent regardless. The live reply path is
not a place to discover that an identity is unresolvable in some corner the
audit missed. Flip ``ECHO_SLACK_TRANSMIT_ENFORCE=1`` once the logs are quiet
for a soak period and refusals become real (``TransmitRefused``).
"""
from __future__ import annotations

import logging
import os
from neo.core.config import env_get
from typing import Any, Optional

from neo.core.transmit import TransmitRefused, host_armed_identity, transmit

log = logging.getLogger("neo.slack_transmit")

#: Slack hard-limits a message at 40k; 3500 keeps posts readable and matches
#: what bot.py chunked at before this module existed.
MAX_CHARS = 3500

ENFORCE_ENV = "NEO_SLACK_TRANSMIT_ENFORCE"


def enforcing() -> bool:
    """True once refusals are real. Read per call so a flip needs no restart."""
    return (env_get(ENFORCE_ENV) or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _slack_api():
    """The ONE Slack sender (env-guarded, allowlisted). Imported lazily so this
    module stays import-safe without a Slack token."""
    from neo.channels.slack import slack_api  # type: ignore
    return slack_api


def post(
    *,
    channel: str,
    text: str = "",
    thread_ts: Optional[str] = None,
    armed_by: Optional[str],
    task_number: Optional[int] = None,
    payload_ref: Optional[str] = None,
    blocks: Optional[list] = None,
    unfurl: bool = True,
    unarmed: str = "refuse",
) -> Any:
    """Put one message into Slack, attributable to a host-verified human.

    Returns the raw Slack API response (callers read ``["ts"]``).
    Raises :class:`~neo.core.transmit.TransmitRefused` when enforcing and
    ``armed_by`` is not a host-armed identity; in soak mode (the default) it
    logs that refusal and sends anyway.

    ``unarmed="send"`` declares a caller that must deliver even with no human
    on record — the recovery reaper, per the super admin's decision. It
    still logs, so "how often does this happen?" stays answerable.
    """
    api = _slack_api()

    def _send():
        return api.post_message(
            channel, text, thread_ts,
            blocks=blocks, unfurl=unfurl,
        )

    ident = host_armed_identity(armed_by)
    if ident is None:
        if unarmed == "send":
            log.warning(
                "slack-transmit UNATTRIBUTED (allowed: %s): channel=%s task=%s "
                "payload=%r armed_by=%r",
                unarmed, channel, task_number, payload_ref, armed_by,
            )
            return _send()
        if not enforcing():
            log.error(
                "slack-transmit WOULD REFUSE (soak mode — sending anyway): "
                "channel=%s task=%s payload=%r armed_by=%r. Set %s=1 to "
                "enforce once these stop appearing.",
                channel, task_number, payload_ref, armed_by, ENFORCE_ENV,
            )
            return _send()
    return transmit(
        channel="slack", armed_by=armed_by, send=_send,
        recipients=[channel], payload_ref=payload_ref,
        task_number=task_number,
    )


def post_chunked(
    *, channel: str, text: str, thread_ts: Optional[str] = None,
    armed_by: Optional[str], task_number: Optional[int] = None,
    limit: int = MAX_CHARS, unarmed: str = "refuse",
) -> Any:
    """``post`` for text that may exceed Slack's limit: split on the last
    newline inside each window so a long answer stays readable. Returns the
    FIRST response (the one a caller records a ts from). Empty text is a
    no-op, not an empty message."""
    if not text:
        return None
    first = None
    pos = 0
    while pos < len(text):
        chunk = text[pos : pos + limit]
        if pos + limit < len(text):
            nl = chunk.rfind("\n")
            if nl > limit // 2:
                chunk = chunk[:nl]
        resp = post(
            channel=channel, text=chunk, thread_ts=thread_ts,
            armed_by=armed_by, task_number=task_number, unarmed=unarmed,
        )
        if first is None:
            first = resp
        pos += len(chunk)
    return first


def post_probe(*, channel: str, text: str, reason: str) -> Any:
    """A machine liveness marker — NOT a message to a human, and never model
    output or task content.

    The socket-mode watchdog posts a ``:heartbeat: hb-<id>`` marker and waits
    for it to round-trip back through the websocket; a failure means the WS is
    half-open and the process must die for systemd to restart it. There is no
    human behind it, so there is no identity to arm it with, and refusing it
    would turn a liveness probe into an outage. It still goes through this
    module (and so through ``slack_api.post_message``'s env guard) rather than
    reaching for Slack's raw post API, and it logs what it is.

    ``neo/tests/test_slack_one_door.py`` pins the caller set to the
    watchdog so this cannot quietly become a second door.
    """
    log.info("slack-transmit probe: channel=%s reason=%s", channel, reason)
    return _slack_api().post_message(channel, text, None, unfurl=False)


__all__ = [
    "MAX_CHARS",
    "ENFORCE_ENV",
    "TransmitRefused",
    "enforcing",
    "post",
    "post_chunked",
    "post_probe",
]
