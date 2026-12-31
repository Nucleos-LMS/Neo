"""G4 — ONE TRANSMIT PATH. The single choke point every outbound send crosses.

Neo has ~24 decision paths and, as of the audit, several of them
still transmit directly — graph.reply in the email channel, fast_brain
speaking through a raw ``messages.create``, ``_place_auto_callback`` dialing
The super admin via Twilio, triage posting Slack on its own token. Each one is a place
where model output can reach a human with no host-armed approval on record.
G1 (host-owned arming) fixed the shape for email card sends:
the HOST verifies the human identity behind a Send, the model never arms
anything. This module generalizes that shape into one function.

THE CONTRACT

    from neo.core.transmit import transmit, TransmitRefused

    transmit(
        channel="email",                 # what kind of wire this crosses
        armed_by=sender_email,           # HOST-verified human identity
        payload_ref=draft_id,            # the draft/approval row being sent
        task_number=tn,                  # optional, for the audit trail
        recipients=[...],                # optional, for the audit trail
        approval_id=...,                 # optional explicit approval row id
        send=lambda: provider.send(...), # the actual wire call, deferred
    )

It FAILS CLOSED: ``armed_by`` must be an email-shaped identity that is not a
known machine author, or ``TransmitRefused`` is raised and ``send`` is never
called. ``None``/empty/"echo" is exactly the shape a synthesized approval
would take, so there is no default sender and no soft failure here.

WHO FILLS ``armed_by``: a verified session (the Send tap's session email), or
a row such a session wrote (a schedule's ``created_by``). Nothing the MODEL
emits may reach this parameter.

MIGRATION: the known direct-transmit call sites are frozen in
``tools/transmit_allowlist.txt`` and a promotion gate in
``tools/neo_promote.py`` refuses any NEW direct transmit outside this
module. The allowlist only shrinks: each offender migrates onto
``transmit()`` and its row is deleted.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Iterable, Optional, TypeVar

log = logging.getLogger("neo.transmit")

T = TypeVar("T")

# Known machine authors — identities that can never arm a transmit. Shared
# with neo/web/routes/tasks.py's G1 arming check (which now delegates here).
MACHINE_AUTHORS = frozenset(
    {"echo", "vulcan", "reminder", "selfdrive-auto", "auto", "system", "email"}
)


class TransmitRefused(RuntimeError):
    """An outbound transmit with no host-armed approval on record.

    Typed so callers can distinguish "the gate refused" (a policy outcome:
    surface it, keep the card for a human tap) from "the wire failed" (a
    provider error: retry/connect-card territory). Never catch-and-send."""

    def __init__(self, channel: str, reason: str,
                 payload_ref: str | None = None):
        self.channel = channel
        self.reason = reason
        self.payload_ref = payload_ref
        super().__init__(
            f"transmit refused on channel={channel!r}"
            + (f" payload={payload_ref!r}" if payload_ref else "")
            + f": {reason}"
        )


def host_armed_identity(sender_email: str | None) -> Optional[str]:
    """The host-verified human identity behind a dispatch, or None to REFUSE.

    Accepts only an email-shaped identity that is not a known machine author.
    ``None``/empty fails closed: an unattributed send is exactly the shape a
    synthesized approval would take, so it is never "send as the default"."""
    s = (sender_email or "").strip().lower()
    if not s or "@" not in s or s in MACHINE_AUTHORS:
        return None
    return s


def transmit(
    *,
    channel: str,
    armed_by: str | None,
    send: Callable[[], T],
    recipients: Iterable[str] | None = None,
    payload_ref: str | None = None,
    approval_id: str | None = None,
    task_number: int | None = None,
) -> T:
    """Dispatch ONE outbound transmit, armed by a host-verified human.

    Verifies ``armed_by`` via :func:`host_armed_identity` and only then calls
    ``send()`` (the deferred provider call), returning its result. No armed
    identity → :class:`TransmitRefused`, and ``send`` is NEVER invoked.

    ``channel`` / ``recipients`` / ``payload_ref`` / ``approval_id`` /
    ``task_number`` exist for the audit line and so each legacy direct-send
    call site can migrate onto this signature without losing what it knew.
    Exceptions raised by ``send()`` propagate unchanged — this function gates,
    it does not absorb provider failures."""
    ident = host_armed_identity(armed_by)
    if ident is None:
        log.error(
            "transmit REFUSED (not host-armed): channel=%s payload=%r "
            "task=%s armed_by=%r",
            channel, payload_ref, task_number, armed_by,
        )
        raise TransmitRefused(
            channel=channel,
            payload_ref=payload_ref,
            reason=(
                "an outbound message is dispatched only by an authenticated "
                "human — no host-verified identity armed this one "
                f"(armed_by={armed_by!r})"
            ),
        )
    rcpt_note: Any = list(recipients) if recipients is not None else None
    log.info(
        "transmit: channel=%s armed_by=%s payload=%r approval=%r task=%s "
        "recipients=%s",
        channel, ident, payload_ref, approval_id, task_number, rcpt_note,
    )
    return send()


# ---------------------------------------------------------------------------
# SMTP — the one raw SMTP wire in the tree.
#
# The G4 lint counts ``smtplib`` anywhere outside this module as a direct
# transmit, and the allowlist only shrinks, so a new SMTP sender has exactly
# one honest home: here, reachable only THROUGH ``transmit()``. There is no
# public "just send it" function — ``transmit_smtp`` arms first, and the
# wire itself is private. TLS is mandatory: implicit TLS, or STARTTLS that
# the server must offer; there is no plaintext fallback, and credentials are
# never sent before TLS is up.
# ---------------------------------------------------------------------------

class SmtpNoTls(RuntimeError):
    """The server did not offer STARTTLS; nothing was sent."""


class SmtpWireError(RuntimeError):
    """An SMTP protocol failure (auth, refused recipient, ...), typed so
    callers need not import smtplib. ``kind`` is the smtplib class name."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


def _smtp_wire(*, host: str, port: int, implicit_tls: bool, context: Any,
               timeout: float, user: str | None, password: str | None,
               message: Any, smtp_cls=None, smtp_ssl_cls=None) -> None:
    import smtplib
    try:
        if implicit_tls:
            cls = smtp_ssl_cls or smtplib.SMTP_SSL
            conn = cls(host, port, timeout=timeout, context=context)
        else:
            cls = smtp_cls or smtplib.SMTP
            conn = cls(host, port, timeout=timeout)
        with conn as s:
            if not implicit_tls:
                s.ehlo()
                if not s.has_extn("starttls"):
                    # NEVER fall back to plaintext: credentials and content
                    # would cross the network in the clear.
                    raise SmtpNoTls("the SMTP server does not offer STARTTLS")
                s.starttls(context=context)
                s.ehlo()
            if user:
                s.login(user, password or "")
            s.send_message(message)
    except smtplib.SMTPException as e:
        raise SmtpWireError(type(e).__name__) from None


def transmit_smtp(*, armed_by: str | None, recipients: Iterable[str],
                  host: str, port: int, implicit_tls: bool, context: Any,
                  timeout: float, user: str | None, password: str | None,
                  message: Any, payload_ref: str | None = None,
                  smtp_cls=None, smtp_ssl_cls=None) -> None:
    """Send one ``EmailMessage`` over SMTP, armed like every transmit.

    Raises :class:`TransmitRefused` (nothing connects), :class:`SmtpNoTls`,
    :class:`SmtpWireError`, or the ``ssl.SSLError`` / ``OSError`` of the
    connection. ``smtp_cls`` / ``smtp_ssl_cls`` let tests supply fakes."""
    rcpts = list(recipients)
    return transmit(
        channel="smtp", armed_by=armed_by, recipients=rcpts,
        payload_ref=payload_ref,
        send=lambda: _smtp_wire(
            host=host, port=port, implicit_tls=implicit_tls, context=context,
            timeout=timeout, user=user, password=password, message=message,
            smtp_cls=smtp_cls, smtp_ssl_cls=smtp_ssl_cls),
    )


# ---------------------------------------------------------------------------
# Twilio voice call — a code read aloud.
#
# Same reasoning as SMTP above: the G4 lint counts the Twilio dial endpoint
# anywhere outside this module as a direct transmit and the allowlist only
# shrinks, so the phone-verification call lives here, reachable only THROUGH
# ``transmit()``. Inline TwiML only — no webhook URL, nothing to re-point.
# The request body carries the code, so nothing about it is ever logged.
# ---------------------------------------------------------------------------

def _twilio_call_wire(*, account_sid: str, auth_token: str, from_number: str,
                      to: str, twiml: str, timeout: float) -> bool:
    import urllib.request
    from base64 import b64encode
    from urllib.parse import urlencode

    auth = b64encode(f"{account_sid}:{auth_token}".encode()).decode()
    data = urlencode({"To": to, "From": from_number, "Twiml": twiml}).encode()
    req = urllib.request.Request(
        f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Calls.json",
        data=data, headers={"Authorization": f"Basic {auth}",
                            "Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return 200 <= int(getattr(resp, "status", 200)) < 300


def transmit_twilio_call(*, armed_by: str | None, to: str, twiml: str,
                         account_sid: str, auth_token: str, from_number: str,
                         payload_ref: str | None = None,
                         timeout: float = 20.0) -> bool:
    """Place ONE outbound Twilio call that plays ``twiml``, armed like every
    transmit. Raises :class:`TransmitRefused` (nothing dials) or the
    ``urllib`` error of the request; True iff Twilio accepted the call."""
    return transmit(
        channel="voice_call", armed_by=armed_by, recipients=[to],
        payload_ref=payload_ref,
        send=lambda: _twilio_call_wire(
            account_sid=account_sid, auth_token=auth_token,
            from_number=from_number, to=to, twiml=twiml, timeout=timeout),
    )


# ---------------------------------------------------------------------------
# Twilio SMS — the reply leg of "Text Neo".
#
# Only ever a reply to a human who texted in from a VERIFIED number: that
# person's own identity arms it (the same shape as a chat reply to the person
# who asked). Sent through the org's A2P Messaging Service, never a bare
# From number, so an unregistered sender can't be used to dodge 10DLC.
# ---------------------------------------------------------------------------

def _twilio_sms_wire(*, account_sid: str, auth_token: str,
                     messaging_service_sid: str, to: str, body: str,
                     timeout: float) -> str:
    import json as _json
    import os as _os
    import urllib.request
    from base64 import b64encode
    from urllib.parse import urlencode

    if _os.environ.get("PYTEST_CURRENT_TEST"):
        raise RuntimeError("transmit: real SMS send attempted under pytest")
    auth = b64encode(f"{account_sid}:{auth_token}".encode()).decode()
    data = urlencode({"To": to, "MessagingServiceSid": messaging_service_sid,
                      "Body": body}).encode()
    req = urllib.request.Request(
        f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json",
        data=data, headers={"Authorization": f"Basic {auth}",
                            "Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return str((_json.load(resp) or {}).get("sid") or "")


def transmit_twilio_sms(*, armed_by: str | None, to: str, body: str,
                        account_sid: str, auth_token: str,
                        messaging_service_sid: str,
                        payload_ref: str | None = None,
                        task_number: int | None = None,
                        timeout: float = 20.0) -> str:
    """Send ONE SMS via a Messaging Service, armed like every transmit.
    Raises :class:`TransmitRefused` (nothing sends) or the ``urllib`` error;
    returns the Message SID."""
    return transmit(
        channel="sms", armed_by=armed_by, recipients=[to],
        payload_ref=payload_ref, task_number=task_number,
        send=lambda: _twilio_sms_wire(
            account_sid=account_sid, auth_token=auth_token,
            messaging_service_sid=messaging_service_sid, to=to, body=body,
            timeout=timeout),
    )
