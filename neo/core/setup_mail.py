"""Deliver the first-run setup code (see ``neo/core/setup_code.py``).

Two delivery paths, chosen in this order:

  a. SMTP, when ``NEO_SMTP_URL`` is set. ``smtps://user:pass@host:465``
     (implicit TLS) or ``smtp://user:pass@host:587`` with MANDATORY STARTTLS.
     The certificate and hostname are verified (``ssl.create_default_context``),
     credentials are only ever sent inside TLS, and a server that does not
     offer STARTTLS is refused — never a plaintext fallback. From is
     ``NEO_SMTP_FROM``. This is the path for an org that wants zero
     dependence on the publisher.

     When ``NEO_SMTP_URL`` is set it is the ONLY path: a broken SMTP config
     surfaces as an error rather than silently routing the code through the
     publisher the org chose not to depend on.

  b. The publisher relay, when the instance is enrolled in the update feed
     (an invite was redeemed): a request signed with the instance's own
     ed25519 key to ``POST /api/neo/feed/v1/setup-code-mail {to, code}``.
     The relay never sees the setup token, so the publisher alone cannot
     open a wizard.

  c. Neither: ``MailDeliveryError("no_mail_delivery")`` naming what to set.

The message is a FIXED template (``render``); the relay renders the same one
server-side and accepts no caller text.
"""
from __future__ import annotations

import json
import os
import ssl
import urllib.parse
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from typing import Optional

SMTP_TIMEOUT = 20
RELAY_PATH = "/api/neo/feed/v1/setup-code-mail"

SUBJECT = "Your Neo setup code"

NO_DELIVERY_GUIDANCE = (
    "This instance cannot send email yet, so it cannot send the setup code. "
    "Either set NEO_SMTP_URL (smtps://user:pass@host:465 or smtp://user:pass@host:587) "
    "and NEO_SMTP_FROM in neo.env, or enroll this instance with a publisher invite "
    "(python3 -m neo.core.neo_feed_client redeem --feed <url> --invite <code>). "
    "Air-gapped installs only: NEO_SETUP_EMAIL_CODE=off turns the emailed code off."
)


class MailDeliveryError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def render(code: str) -> tuple[str, str, str]:
    """(subject, text, html) — the ONLY message this feature ever sends."""
    code = str(code)
    text = (f"Your Neo setup code is {code}\n\n"
            "It expires in 10 minutes.\n\n"
            "If you did not start a Neo setup, ignore this email.\n")
    html = ("<p>Your Neo setup code is</p>"
            f"<p style=\"font-size:24px;font-weight:600;letter-spacing:4px\">{code}</p>"
            "<p>It expires in 10 minutes.</p>"
            "<p style=\"color:#6b7280;font-size:12px\">If you did not start a Neo setup, "
            "ignore this email.</p>")
    return SUBJECT, text, html


# ---------------------------------------------------------------------------
# SMTP
# ---------------------------------------------------------------------------

def smtp_config() -> Optional[dict]:
    """Parsed NEO_SMTP_URL, None when unset. Raises MailDeliveryError for a
    URL that would mean plaintext or is malformed."""
    raw = (os.environ.get("NEO_SMTP_URL") or "").strip()
    if not raw:
        return None
    try:
        u = urllib.parse.urlsplit(raw)
        port = u.port
    except ValueError:
        raise MailDeliveryError("smtp_misconfigured", "NEO_SMTP_URL is not a valid URL") from None
    if u.scheme not in ("smtps", "smtp"):
        raise MailDeliveryError("smtp_misconfigured",
                                "NEO_SMTP_URL must start with smtps:// (port 465) or smtp:// "
                                "(port 587, STARTTLS)")
    if not u.hostname:
        raise MailDeliveryError("smtp_misconfigured", "NEO_SMTP_URL has no host")
    sender = (os.environ.get("NEO_SMTP_FROM") or "").strip()
    user = urllib.parse.unquote(u.username or "")
    if not sender and "@" in user:
        sender = user
    if not sender or "@" not in sender:
        raise MailDeliveryError("smtp_misconfigured", "set NEO_SMTP_FROM to the From address")
    return {"implicit_tls": u.scheme == "smtps", "host": u.hostname,
            "port": port or (465 if u.scheme == "smtps" else 587),
            "user": user, "password": urllib.parse.unquote(u.password or ""),
            "from": sender}


def _tls_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()        # verifies chain + hostname
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def send_smtp(to: str, code: str, *, cfg: Optional[dict] = None,
              smtp_cls=None, smtp_ssl_cls=None) -> None:
    subject, text, html = render(code)
    send_smtp_message(to, subject, text, html, payload_ref="neo-setup-code", cfg=cfg,
                      smtp_cls=smtp_cls, smtp_ssl_cls=smtp_ssl_cls)


def send_smtp_message(to: str, subject: str, text: str, html: str, *, payload_ref: str,
                      cfg: Optional[dict] = None, smtp_cls=None, smtp_ssl_cls=None) -> None:
    """One FIXED-template message over NEO_SMTP_URL (TLS only). Callers pass
    a rendered template, never caller-supplied text."""
    cfg = cfg or smtp_config()
    if not cfg:
        raise MailDeliveryError("smtp_not_configured")
    from neo.core.env_guard import assert_can_send
    assert_can_send("email")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr(("Neo", cfg["from"]))
    msg["To"] = to
    msg["Message-ID"] = make_msgid(domain=cfg["from"].rsplit("@", 1)[-1])
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    from neo.core import transmit as tx
    try:
        # Through the one transmit path (G4). armed_by is the address the
        # code goes TO: fixed server-side (installer prefill, or pinned once
        # by the setup-link holder), never browser- or model-supplied, and
        # the only recipient. The mail is self-addressed by construction.
        tx.transmit_smtp(
            armed_by=to, recipients=[to], payload_ref=payload_ref,
            host=cfg["host"], port=cfg["port"], implicit_tls=cfg["implicit_tls"],
            context=_tls_context(), timeout=SMTP_TIMEOUT,
            user=cfg["user"], password=cfg["password"], message=msg,
            smtp_cls=smtp_cls, smtp_ssl_cls=smtp_ssl_cls)
    except tx.TransmitRefused:
        raise MailDeliveryError("smtp_failed", "transmit refused") from None
    except tx.SmtpNoTls:
        # NEVER fall back to plaintext (enforced in transmit._smtp_wire).
        raise MailDeliveryError("smtp_no_tls",
                                "the SMTP server does not offer STARTTLS; refusing to send") from None
    except tx.SmtpWireError as e:
        raise MailDeliveryError("smtp_failed", e.kind) from None
    except ssl.SSLError as e:
        raise MailDeliveryError("smtp_tls_failed", f"TLS failed: {type(e).__name__}") from None
    except OSError as e:
        raise MailDeliveryError("smtp_failed", type(e).__name__) from None


# ---------------------------------------------------------------------------
# publisher relay
# ---------------------------------------------------------------------------

def _feed_client():
    from neo.core.neo_feed_client import FeedClient
    return FeedClient()


def relay_enrolled(client=None) -> bool:
    try:
        return bool((client or _feed_client()).enrolled())
    except Exception:  # noqa: BLE001 — unreadable identity = not enrolled
        return False


def send_relay(to: str, code: str, *, client=None) -> None:
    from neo.core.neo_feed_client import FeedClientError
    cl = client or _feed_client()
    if not relay_enrolled(cl):
        raise MailDeliveryError("relay_not_enrolled")
    body = json.dumps({"to": to, "code": str(code)}).encode()
    try:
        cl._call(cl._signed("POST", cl._url(RELAY_PATH), body))
    except FeedClientError as e:
        if e.status == 429:
            raise MailDeliveryError("relay_rate_limited", "the publisher is rate-limiting setup mail") from None
        raise MailDeliveryError("relay_failed", str(e)[:200]) from None


# ---------------------------------------------------------------------------
# choose + deliver
# ---------------------------------------------------------------------------

def method() -> Optional[str]:
    """Which path ``deliver`` would use: "smtp", "relay", or None. No network.
    A set-but-broken NEO_SMTP_URL still answers "smtp" (deliver reports why)."""
    if (os.environ.get("NEO_SMTP_URL") or "").strip():
        return "smtp"
    if relay_enrolled():
        return "relay"
    return None


def deliver(to: str, code: str) -> str:
    """Send the code; returns the method used. Raises MailDeliveryError."""
    m = method()
    if m == "smtp":
        send_smtp(to, code)
        return "smtp"
    if m == "relay":
        send_relay(to, code)
        return "relay"
    raise MailDeliveryError("no_mail_delivery", NO_DELIVERY_GUIDANCE)
