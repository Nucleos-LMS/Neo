"""D2/S2 — ONE SLACK DOOR, as Slack's half of ``neo.core.outbound``.

Every byte Neo puts into Slack leaves here. The arming rule, soak mode,
chunking and the probe's contract are the unified door's
(``neo/core/outbound.py``); what is Slack's is only the sender —
``slack_api.post_message`` (env-guarded: it refuses to transmit unless
``VULCAN_ENV == "prod"`` and always under pytest) — and Slack's 3500-char
readable limit.

History: Neo's main Slack answer used to leave through Bolt's injected
``say`` helper, outside this repo and so outside the promotion gate's file
walk and the env guard. One door closed that.

    from neo.domain.app_plugins.slack import transmit as slack_transmit
    slack_transmit.post(channel=ch, text=body, thread_ts=ts,
                        armed_by=requester_email, task_number=tn)

``armed_by`` is the HOST-resolved human (requester for a reply, the tapping
human for a card, the stored requester for a recovery post — which may use
``unarmed="send"``). Flip ``NEO_SLACK_TRANSMIT_ENFORCE=1`` to make refusals
real once the ``slack-transmit WOULD REFUSE`` lines stop.
"""
from __future__ import annotations

from typing import Any, Optional

from neo.core import outbound
from neo.core.transmit import TransmitRefused

SLUG = "slack"

#: Slack hard-limits a message at 40k; 3500 keeps posts readable and matches
#: what bot.py chunked at before the door existed.
MAX_CHARS = 3500

ENFORCE_ENV = outbound.enforce_env(SLUG)


def enforcing() -> bool:
    """True once refusals are real. Read per call so a flip needs no restart."""
    return outbound.enforcing(SLUG)


def _slack_api():
    """The ONE Slack sender (env-guarded, allowlisted). Imported lazily so this
    module stays import-safe without a Slack token."""
    from neo.channels.slack import slack_api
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
    Returns the raw Slack API response (callers read ``["ts"]``)."""
    api = _slack_api()

    def _send():
        return api.post_message(
            channel, text, thread_ts,
            blocks=blocks, unfurl=unfurl,
        )

    return outbound.post(
        SLUG, send=_send, channel=channel, armed_by=armed_by,
        task_number=task_number, payload_ref=payload_ref, unarmed=unarmed,
    )


def post_chunked(
    *, channel: str, text: str, thread_ts: Optional[str] = None,
    armed_by: Optional[str], task_number: Optional[int] = None,
    limit: int = MAX_CHARS, unarmed: str = "refuse",
) -> Any:
    """``post`` for text that may exceed Slack's limit (split on newlines).
    Returns the FIRST response. Empty text is a no-op."""
    return outbound.post_chunked(
        post_one=lambda **kw: post(**kw), text=text, limit=limit,
        channel=channel, thread_ts=thread_ts, armed_by=armed_by,
        task_number=task_number, unarmed=unarmed,
    )


def post_probe(*, channel: str, text: str, reason: str) -> Any:
    """The socket-mode watchdog's ``:heartbeat:`` marker — a machine liveness
    probe, never a message to a human (see ``outbound.post_probe``).
    ``neo/tests/test_slack_one_door.py`` pins the caller set to the
    watchdog so this cannot quietly become a second door."""
    return outbound.post_probe(
        SLUG, channel=channel, reason=reason,
        send=lambda: _slack_api().post_message(channel, text, None,
                                               unfurl=False),
    )


__all__ = [
    "MAX_CHARS",
    "ENFORCE_ENV",
    "TransmitRefused",
    "enforcing",
    "post",
    "post_chunked",
    "post_probe",
]
