"""Approval backbone for the sensitivity gate (Phase 3).

When Neo holds a reply for the data owner's approval, we mint a signed,
expiring magic-link and deliver Approve/Deny to the owner via their channel
of choice. Every channel funnels to the SAME web app endpoint
(/approve/{token}, /deny/{token}), so there's one decision backend and no
per-channel reply parsing:

  - a chat app: its own card, built by that app's plugin
    (``approval_blocks(slug, ...)`` → ``neo.domain.app_plugins.<slug>``).
  - Teams : Adaptive Card with Action.OpenUrl buttons (via MS Graph).
  - SMS   : text with the two tap-links (via Twilio REST).
  - Email : message with Approve/Deny links (via MS Graph sendMail).

The token is HMAC-signed and carries the request_id + expiry; single-use is
enforced by the DB row's status (resolve only flips a 'pending' row). The
owner is ALWAYS also notified on the default chat channel regardless of
channel (admin trail).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
from neo.core.config import setting
import time
import urllib.request
from pathlib import Path
from typing import Any

log = logging.getLogger("neo.approvals")

def _public_base() -> str:
    """ECHO_PUBLIC_BASE, else the org's public_base_url ("" = relative links)."""
    env = (setting("PUBLIC_BASE") or "").strip()
    if env:
        return env.rstrip("/")
    from neo.core import public_urls
    return public_urls.base_url()


TOKEN_TTL_SEC = int(setting("APPROVAL_TTL_SEC", str(7 * 24 * 3600)))
# Never a constant fallback: see neo.core.config.signing_secret.
_SECRET = setting("APPROVAL_SECRET") or __import__(
    "neo.core.config", fromlist=["signing_secret"]).signing_secret()
_PREFS_PATH = Path(
    setting(
        "APPROVAL_PREFS_PATH",
        str(__import__("neo.core.paths", fromlist=["creds_dir_at_import"]).creds_dir_at_import()
            / "approval_prefs.json"),
    )
)


# --- signed tokens ----------------------------------------------------------

def _sign(payload: str) -> str:
    return hmac.new(_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()[:32]


def mint_token(request_id: str, *, ttl: int | None = None) -> str:
    exp = int(time.time()) + (ttl if ttl is not None else TOKEN_TTL_SEC)
    payload = f"{request_id}|{exp}"
    raw = f"{payload}|{_sign(payload)}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def verify_token(token: str) -> str | None:
    """Return request_id if the token is well-formed, unexpired, and signed by
    us; else None. (Single-use is enforced separately by DB row status.)"""
    try:
        pad = "=" * (-len(token) % 4)
        raw = base64.urlsafe_b64decode(token + pad).decode()
        request_id, exp_s, sig = raw.split("|")
        if not hmac.compare_digest(sig, _sign(f"{request_id}|{exp_s}")):
            return None
        if int(exp_s) < int(time.time()):
            return None
        return request_id
    except Exception:
        return None


def approval_urls(token: str) -> tuple[str, str]:
    base = _public_base()
    return f"{base}/approve/{token}", f"{base}/deny/{token}"


# --- per-user channel preference --------------------------------------------

def default_channel() -> str:
    """The first shipped app (slug order) whose plugin builds an approval
    card -- derived from shipped code, never a record field; "email" when no
    app ships one."""
    from neo.core import app_plugins

    for slug in app_plugins.shipped_slugs():
        if app_plugins.hook(slug, "approval_blocks") is not None:
            return slug
    return "email"


def get_pref(user_id: str) -> dict[str, Any]:
    """Owner's approval-channel preference. Defaults to a DM on the default
    chat app (:func:`default_channel`).

    JSON file: { "<user_id>": {"channel": "<app slug>|sms|email|teams",
                               "contact": "<phone|email|teams-id>"} }
    """
    try:
        data = json.loads(_PREFS_PATH.read_text())
        pref = data.get(user_id)
        if isinstance(pref, dict) and pref.get("channel"):
            return pref
    except Exception:
        pass
    return {"channel": default_channel(), "contact": user_id}


# --- delivery: a chat app's card (built by its plugin, posted by the caller) --

def approval_blocks(slug: str, **kw) -> list[dict] | None:
    """The approval card for app ``slug``, built by its plugin's
    ``approval_blocks`` hook (keyword args: requester_id, channel_id,
    request_text, held_preview, approve_url, deny_url). None when that app
    ships no such card -- the caller falls back to its own channel."""
    from neo.core import app_plugins

    fn = app_plugins.hook(slug, "approval_blocks")
    return fn(**kw) if fn is not None else None


def __getattr__(name: str):
    """``<slug>_approval_blocks`` -- the pre-S4 per-app name -- resolves to
    that app's plugin hook, so old importers keep working unchanged."""
    suffix = "_approval_blocks"
    if name.endswith(suffix) and not name.startswith("_"):
        from neo.core import app_plugins

        fn = app_plugins.hook(name[: -len(suffix)], "approval_blocks")
        if fn is not None:
            return fn
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# --- delivery: SMS via Twilio REST ------------------------------------------

def send_sms(to_number: str, body: str) -> bool:
    sid = os.environ.get("TWILIO_ACCOUNT_SID", "")
    tok = os.environ.get("TWILIO_AUTH_TOKEN", "")
    from neo.core.org_config import env_or
    frm = env_or("voice_from_number", "TWILIO_PHONE_NUMBER")
    if not (sid and tok and to_number and frm):
        log.warning("approvals.send_sms: missing Twilio creds or number")
        return False
    from base64 import b64encode
    from urllib.parse import quote
    auth = b64encode(f"{sid}:{tok}".encode()).decode()
    data = (f"To={quote(to_number)}&From={quote(frm)}&Body={quote(body)}").encode()
    req = urllib.request.Request(
        f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
        data=data, headers={"Authorization": f"Basic {auth}",
                            "Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=20)
        return True
    except Exception:
        log.exception("approvals.send_sms failed")
        return False


# --- delivery: Email + Teams via MS Graph (owner acts as themselves) ---------

def _graph_client():
    try:
        from neo.domain.ms_graph import GraphClient  # type: ignore
        return GraphClient()
    except Exception:
        log.exception("approvals: GraphClient unavailable")
        return None


def send_email(to_addr: str, subject: str, html_body: str) -> bool:
    gc = _graph_client()
    if not gc or not to_addr:
        return False
    try:
        # GraphClient exposes mail send via the Mail.Send scope.
        gc.send_mail(to=[to_addr], subject=subject, html=html_body)  # type: ignore[attr-defined]
        return True
    except Exception:
        log.exception("approvals.send_email failed")
        return False


def send_teams(teams_user_id: str, text: str) -> bool:
    gc = _graph_client()
    if not gc or not teams_user_id:
        return False
    try:
        gc.send_teams_chat(teams_user_id, text)  # type: ignore[attr-defined]
        return True
    except Exception:
        log.exception("approvals.send_teams failed")
        return False
