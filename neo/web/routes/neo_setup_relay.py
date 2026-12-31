"""``POST /api/neo/feed/v1/setup-code-mail`` — the publisher mails a fresh
Neo box its first-run setup code.

A brand-new instance often has no mail server of its own yet, but it IS
enrolled in the update feed (the installer redeemed an invite), so it can
make a request signed with its own ed25519 key. This route is the
publisher's half; ``neo/core/setup_mail.send_relay`` is the instance's.

What keeps this from being an open mail relay:

  * Only the publisher serves it (org setting ``publisher_enabled``); off ->
    404, exactly like the rest of the feed.
  * Every request is signed by an ENROLLED, unrevoked instance, checked by
    the feed's own ``authenticate`` (signature, timestamp skew, replay).
    Reused by import; ``neo_feed.py`` is not edited.
  * FIXED template (``setup_mail.render``). The caller supplies a recipient
    and a code that must be exactly six digits. Any other field is ignored —
    nothing the caller sends becomes text in the mail.
  * One syntactically valid address, no lists, no display names, no headers.
  * Rate limits, persisted in the state DB: per instance 5/hour and 15 ever,
    per recipient 5/hour.
  * The log records the instance id and a MASKED recipient, never the code.

The relay never receives the setup token, so the publisher alone can never
open anyone's wizard: it only ever learns a code, not the link.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from neo.core import neo_feed as feed
from neo.core import setup_code, setup_link, setup_mail

from .neo_feed import _authed, _err, _off, _publisher_enabled

log = logging.getLogger("neo.web.neo_setup_relay")
router = APIRouter(prefix="/api/neo/feed")

PER_INSTANCE_HOUR = 5
PER_INSTANCE_LIFETIME = 15
PER_RECIPIENT_HOUR = 5


def _table(c) -> None:
    # Its own table: neo_feed_rate's sliding window prunes every bucket with
    # the caller's window, so a lifetime count cannot live there.
    c.execute("CREATE TABLE IF NOT EXISTS neo_setup_relay_sends ("
              " instance_id TEXT NOT NULL,"
              " rcpt_hash TEXT NOT NULL,"
              " at REAL NOT NULL)")
    c.execute("CREATE INDEX IF NOT EXISTS neo_setup_relay_inst"
              " ON neo_setup_relay_sends(instance_id, at)")
    c.execute("CREATE INDEX IF NOT EXISTS neo_setup_relay_rcpt"
              " ON neo_setup_relay_sends(rcpt_hash, at)")


def _rcpt_hash(addr: str) -> str:
    return hashlib.sha256(addr.strip().lower().encode()).hexdigest()


def allow_and_record(instance_id: str, rcpt: str, *, db_path: Optional[str] = None,
                     now: Optional[float] = None) -> Optional[str]:
    """None when allowed (and the send is recorded), else the limit hit."""
    now = float(now if now is not None else time.time())
    rh = _rcpt_hash(rcpt)
    with feed._conn(db_path) as c:
        _table(c)
        c.execute("BEGIN IMMEDIATE")
        life = c.execute("SELECT COUNT(*) FROM neo_setup_relay_sends WHERE instance_id = ?",
                         (instance_id,)).fetchone()[0]
        if life >= PER_INSTANCE_LIFETIME:
            return "instance_lifetime"
        hour = c.execute("SELECT COUNT(*) FROM neo_setup_relay_sends"
                         " WHERE instance_id = ? AND at > ?",
                         (instance_id, now - 3600)).fetchone()[0]
        if hour >= PER_INSTANCE_HOUR:
            return "instance_hourly"
        r_hour = c.execute("SELECT COUNT(*) FROM neo_setup_relay_sends"
                           " WHERE rcpt_hash = ? AND at > ?", (rh, now - 3600)).fetchone()[0]
        if r_hour >= PER_RECIPIENT_HOUR:
            return "recipient_hourly"
        c.execute("INSERT INTO neo_setup_relay_sends (instance_id, rcpt_hash, at) VALUES (?, ?, ?)",
                  (instance_id, rh, now))
    return None


def valid_recipient(to) -> bool:
    """Exactly one bare address: no display name, list, whitespace or header
    characters. (setup_code.valid_email already refuses , ; < > quotes.)"""
    if not isinstance(to, str) or to != to.strip():
        return False
    if any(ch in to for ch in "\r\n\t\x00 "):
        return False
    return setup_code.valid_email(to) and to.count("@") == 1


def send_system_mail(to: str, subject: str, html: str, *,
                     payload_ref: str = "neo-setup-code") -> None:
    """The publisher's system sender: the shared assistant mailbox through
    the app-only Graph client (the same path notify_user uses for every
    system notification). NOT approvals.send_email, which sends as the
    super admin's personal mailbox via their delegated token."""
    from neo.core.transmit import transmit
    from neo.domain import email_app
    # Through the one transmit path (G4). armed_by is the single recipient:
    # the template is fixed and the mail only ever goes to that address.
    transmit(channel="email", armed_by=to, recipients=[to],
             payload_ref=payload_ref,
             # save_to_sent=False: the publisher's mailbox must not keep a
             # copy. A setup link in Sent Items is a live credential at rest.
             send=lambda: email_app.AppOnlyGraphClient().send_mail(
                 to=[to], subject=subject, body_html=html, save_to_sent=False))


@router.post("/v1/setup-code-mail")
async def setup_code_mail(request: Request):
    if not _publisher_enabled():
        return _off()
    try:
        inst, raw = await _authed(request)
    except feed.FeedError as e:
        return _err(e)
    try:
        body = json.loads(raw or b"null")
    except ValueError:
        return JSONResponse({"error": "bad_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad_json"}, status_code=400)
    to = body.get("to")
    code = body.get("code")
    if not valid_recipient(to):
        return JSONResponse({"error": "bad_recipient"}, status_code=400)
    if not (isinstance(code, str) and len(code) == 6 and code.isascii() and code.isdigit()):
        return JSONResponse({"error": "bad_code"}, status_code=400)
    iid = inst["instance_id"]
    masked = setup_code.mask_email(to)
    try:
        hit = allow_and_record(iid, to)
    except Exception:  # noqa: BLE001 — limiter unreadable: refuse, never wave through
        log.warning("setup-relay: limiter unavailable; refusing %s", iid, exc_info=True)
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    if hit:
        log.info("setup-relay: %s -> %s refused (%s)", iid, masked, hit)
        return JSONResponse({"error": "rate_limited", "limit": hit}, status_code=429)
    subject, _text, html = setup_mail.render(code)   # FIXED template, nothing else
    try:
        send_system_mail(to, subject, html)
    except Exception as e:  # noqa: BLE001
        log.warning("setup-relay: %s -> %s send failed: %s", iid, masked, type(e).__name__)
        return JSONResponse({"error": "send_failed"}, status_code=502)
    log.info("setup-relay: %s -> %s sent", iid, masked)
    return JSONResponse({"ok": True})


@router.post("/v1/setup-link-mail")
async def setup_link_mail(request: Request):
    """Mail a box its one-time setup LINK (the emailed-install flow).

    Stricter than the code relay, because this mail carries a credential:
      * the recipient must be the address the instance ENROLLED with (bound
        at redeem from the email-bound invite), else 403. A box cannot use
        the publisher to mail a link anywhere else;
      * the link must be a well-formed setup link of the given kind
        (``setup_link.valid_link``); it is the only caller text in the mail;
      * the same persisted rate limits as the code relay;
      * nothing is stored: no body in the log, not saved to Sent Items.
    """
    if not _publisher_enabled():
        return _off()
    try:
        inst, raw = await _authed(request)
    except feed.FeedError as e:
        return _err(e)
    try:
        body = json.loads(raw or b"null")
    except ValueError:
        return JSONResponse({"error": "bad_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad_json"}, status_code=400)
    to, kind, link = body.get("to"), body.get("kind"), body.get("link")
    if not valid_recipient(to):
        return JSONResponse({"error": "bad_recipient"}, status_code=400)
    bound = inst.get("email") or ""
    if not bound or to.lower() != str(bound).strip().lower():
        log.info("setup-link-relay: %s -> %s refused (recipient_not_bound)",
                 inst["instance_id"], setup_code.mask_email(to))
        return JSONResponse({"error": "recipient_not_bound"}, status_code=403)
    if not setup_link.valid_link(kind, link):
        return JSONResponse({"error": "bad_link"}, status_code=400)
    iid = inst["instance_id"]
    masked = setup_code.mask_email(to)
    try:
        hit = allow_and_record(iid, to)
    except Exception:  # noqa: BLE001 — limiter unreadable: refuse
        log.warning("setup-link-relay: limiter unavailable; refusing %s", iid, exc_info=True)
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    if hit:
        log.info("setup-link-relay: %s -> %s refused (%s)", iid, masked, hit)
        return JSONResponse({"error": "rate_limited", "limit": hit}, status_code=429)
    subject, _text, html = setup_link.render(kind, link)
    try:
        send_system_mail(to, subject, html, payload_ref="neo-setup-link")
    except Exception as e:  # noqa: BLE001
        log.warning("setup-link-relay: %s -> %s send failed: %s", iid, masked, type(e).__name__)
        return JSONResponse({"error": "send_failed"}, status_code=502)
    log.info("setup-link-relay: %s -> %s sent (%s)", iid, masked, kind)
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------------------
# Password reset mail. A box whose only outbound mail
# is this relay still needs "Forgot password?" to work for the address it
# enrolled with (the sole administrator who got locked out). Same binding as
# the setup link: the recipient must be the instance's ENROLLED address, the
# templates are fixed (``password_reset.render``), the only caller text is a
# well-formed reset link. Its own limiter table, with no lifetime cap (a reset
# is not a one-time install event): per instance 10/hour, per recipient 5/hour.

PW_PER_INSTANCE_HOUR = 10
PW_PER_RECIPIENT_HOUR = 5


def allow_password_mail(instance_id: str, rcpt: str, *, db_path: Optional[str] = None,
                        now: Optional[float] = None) -> Optional[str]:
    now = float(now if now is not None else time.time())
    rh = _rcpt_hash(rcpt)
    with feed._conn(db_path) as c:
        c.execute("CREATE TABLE IF NOT EXISTS neo_password_relay_sends ("
                  " instance_id TEXT NOT NULL, rcpt_hash TEXT NOT NULL, at REAL NOT NULL)")
        c.execute("CREATE INDEX IF NOT EXISTS neo_password_relay_inst"
                  " ON neo_password_relay_sends(instance_id, at)")
        c.execute("BEGIN IMMEDIATE")
        c.execute("DELETE FROM neo_password_relay_sends WHERE at < ?", (now - 7200,))
        hour = c.execute("SELECT COUNT(*) FROM neo_password_relay_sends"
                         " WHERE instance_id = ? AND at > ?",
                         (instance_id, now - 3600)).fetchone()[0]
        if hour >= PW_PER_INSTANCE_HOUR:
            return "instance_hourly"
        r_hour = c.execute("SELECT COUNT(*) FROM neo_password_relay_sends"
                           " WHERE rcpt_hash = ? AND at > ?", (rh, now - 3600)).fetchone()[0]
        if r_hour >= PW_PER_RECIPIENT_HOUR:
            return "recipient_hourly"
        c.execute("INSERT INTO neo_password_relay_sends (instance_id, rcpt_hash, at)"
                  " VALUES (?, ?, ?)", (instance_id, rh, now))
    return None


@router.post("/v1/password-mail")
async def password_mail(request: Request):
    from neo.core import password_reset
    if not _publisher_enabled():
        return _off()
    try:
        inst, raw = await _authed(request)
    except feed.FeedError as e:
        return _err(e)
    try:
        body = json.loads(raw or b"null")
    except ValueError:
        return JSONResponse({"error": "bad_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad_json"}, status_code=400)
    to, kind, link = body.get("to"), body.get("kind"), body.get("link")
    if not valid_recipient(to):
        return JSONResponse({"error": "bad_recipient"}, status_code=400)
    iid = inst["instance_id"]
    masked = setup_code.mask_email(to)
    bound = inst.get("email") or ""
    if not bound or to.lower() != str(bound).strip().lower():
        log.info("password-relay: %s -> %s refused (recipient_not_bound)", iid, masked)
        return JSONResponse({"error": "recipient_not_bound"}, status_code=403)
    if kind not in password_reset.KINDS:
        return JSONResponse({"error": "bad_kind"}, status_code=400)
    if kind == "reset" and not password_reset.valid_link(link):
        return JSONResponse({"error": "bad_link"}, status_code=400)
    try:
        hit = allow_password_mail(iid, to)
    except Exception:  # noqa: BLE001 — limiter unreadable: refuse
        log.warning("password-relay: limiter unavailable; refusing %s", iid, exc_info=True)
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    if hit:
        log.info("password-relay: %s -> %s refused (%s)", iid, masked, hit)
        return JSONResponse({"error": "rate_limited", "limit": hit}, status_code=429)
    subject, _text, html = password_reset.render(kind, link if kind == "reset" else None)
    try:
        send_system_mail(to, subject, html, payload_ref=f"neo-password-{kind}")
    except Exception as e:  # noqa: BLE001
        log.warning("password-relay: %s -> %s send failed: %s", iid, masked, type(e).__name__)
        return JSONResponse({"error": "send_failed"}, status_code=502)
    log.info("password-relay: %s -> %s sent (%s)", iid, masked, kind)
    return JSONResponse({"ok": True})


def register_router(app) -> None:
    app.include_router(router)
