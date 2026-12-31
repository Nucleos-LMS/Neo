"""Microsoft Teams chat bot — inbound Bot Framework webhook for Neo.

Status
------
WIRED: ``neo/web/app.py`` registers this router unconditionally. The route
answers 404 unless ``TEAMS_BOT_APP_ID`` is set, and every request must carry a
Bot Framework bearer whose RS256 signature verifies (see "Inbound auth").

Why this lives in the web app (and not the Slack channel)
-------------------------------------------
The Slack surface talks to Slack over an OUTBOUND socket-mode connection: Slack
needs no public URL because the bot dials out. Microsoft Teams / the Bot
Framework is the opposite shape: the Bot Framework Service POSTs every Activity
(a message, a member-added event, etc.) to a public HTTPS endpoint that the
bot registration points at. The web app is Neo's existing public FastAPI surface
(the public host, ``neo/web/app.py:create_app``), so the inbound webhook
belongs here.

The Neo conversation model — mirrored from Slack
-------------------------------------------------
We deliberately reproduce ``neo/channels/slack/bot.py``'s behaviour:

  * **Respond ONLY when @mentioned.** Slack's rule is "only when the bot is
    tagged". The Teams analogue: an Activity carries an ``entities`` array; a
    direct @mention of the bot appears as an entity of ``type == "mention"``
    whose ``mentioned.id`` equals the bot's id. No such entity → we ignore the
    message (HTTP 200, empty), exactly like Slack staying silent on side-talk.
  * **sender → person** from the Activity's ``from.aadObjectId`` + the
    ``channelData.tenant.id``: the tenant must be the org's own, and the object
    id is looked up in the org directory (Graph ``/users/{id}``) to get the
    sender's address. ``from.email`` / UPN fields in the body are NEVER used as
    the requester. No directory match → the message is dropped.
  * **same brain**: ``neo.core.runner.run(...)`` with the Slack system prompt
    (``build_slack_prompt``) — one Neo, same session/task plumbing as chat.py.
  * **same sensitivity gate**: ``neo.core.sensitivity.classify`` screens the
    drafted reply before it is posted when the requester isn't the data owner;
    ``block`` → refuse in-thread, ``ask_owner`` → hold + mint an approval
    magic-link (reusing ``neo.core.approvals``), ``share`` → redact PII + post.

Outbound replies
----------------
To reply we call the Bot Framework Connector REST API on the ``serviceUrl``
that came in on the inbound Activity::

    POST {serviceUrl}/v3/conversations/{conversationId}/activities
    Authorization: Bearer <token>

The bearer token is a client-credentials token for the bot's own app identity,
issued by the Bot Framework token endpoint
(``https://login.microsoftonline.com/botframework.com/oauth2/v2.0/token``)
with ``scope=https://api.botframework.com/.default``, using
``TEAMS_BOT_APP_ID`` + ``TEAMS_BOT_APP_PASSWORD`` from the Azure Bot
registration.

Inbound auth
------------
Genuine Bot Framework requests carry an ``Authorization: Bearer <JWT>`` issued
by the Bot Framework / Entra. ``authenticate_inbound`` does the full check the
webhook relies on: a structural pass (``validate_inbound_jwt``) followed by
real signature verification (``verify_signature``) — it fetches the OpenID
config + JWKS from
``https://login.botframework.com/v1/.well-known/openidconfiguration`` and
verifies the RS256 signature, ``aud`` (== our app id), ``exp`` and ``iss``
against the Bot Framework issuer set, plus the ``serviceUrl`` claim against
the Activity. It fails CLOSED on any error. There is NO bypass: no dev mode, no
``TEAMS_VERIFY_SIGNATURE`` switch: signature verification cannot be turned off.
"""
from __future__ import annotations

# Repo-relative paths (never hardcode an install path — worktrees,
# alternate checkouts, and other orgs' installs all break on it).
from neo.core.legacy_names import LEGACY_PRIMARY_AUTHOR
from pathlib import Path as _PathForRepoDir
_REPO_DIR = str(_PathForRepoDir(__file__).resolve().parents[3])

import base64
import json
import logging
import os
from neo.core.config import setting
import functools
import re
import sys
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

log = logging.getLogger("neo.web.teams")
router = APIRouter()

# Mirror this logger to a file we can read without journald access, so the
# inbound Teams flow (auth result, conversation type, mention, reply posted)
# is debuggable. Best-effort: if the path isn't writable we just skip it.
try:
    _tlog_path = Path(__file__).resolve().parents[3] / "data" / "teams.log"
    _tlog_path.parent.mkdir(parents=True, exist_ok=True)
    if not any(
        isinstance(h, logging.FileHandler)
        and getattr(h, "baseFilename", "") == str(_tlog_path)
        for h in log.handlers
    ):
        _fh = logging.FileHandler(_tlog_path)
        _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(_fh)
        log.setLevel(logging.INFO)
except Exception:  # noqa: BLE001
    pass

# --- env / config -----------------------------------------------------------
# These come from the Azure Bot registration the owner will create. Without them the
# inbound path still parses + decides (useful for tests), but the OUTBOUND
# reply can't authenticate, so we log + skip the post.
TEAMS_BOT_APP_ID = os.environ.get("TEAMS_BOT_APP_ID", "")
TEAMS_BOT_APP_PASSWORD = os.environ.get("TEAMS_BOT_APP_PASSWORD", "")
# Single-tenant bots MUST mint the connector token from their OWN tenant
# authority; the multi-tenant ``botframework.com`` authority returns HTTP 400
# for them. When this is set we use it; otherwise we fall back to the
# multi-tenant authority.
TEAMS_BOT_TENANT_ID = os.environ.get("TEAMS_BOT_TENANT_ID", "")

# Bot Framework client-credentials token endpoint + audience.
_BF_SCOPE = "https://api.botframework.com/.default"


def _bf_token_url() -> str:
    """Connector-token endpoint: tenant-specific for single-tenant bots,
    else the multi-tenant Bot Framework authority."""
    tenant = TEAMS_BOT_TENANT_ID.strip() or "botframework.com"
    return f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"

# --- Inbound signature verification (Bot Framework JWKS) --------------------
# The Bot Framework signs every inbound Activity's bearer with keys published
# at this OpenID metadata document; we fetch the jwks_uri from it, then verify
# the token's RS256 signature, issuer, audience (== our app id) and expiry.
# Verification is ALWAYS on (no env bypass). Fail CLOSED on
# any error so a forged or unverifiable token can never reach the brain.
_BF_OPENID_CONFIG = "https://login.botframework.com/v1/.well-known/openidconfiguration"
# Valid issuers the Bot Framework / Teams channel stamps on connector tokens.
_BF_VALID_ISSUERS = (
    "https://api.botframework.com",
)
# Cached PyJWKClient (caches the signing keys internally + refreshes on miss).
# The OpenID config / JWKS are re-fetched at most once a day.
_JWKS_TTL_SECS = 24 * 3600
_jwk_client = None
_jwk_client_at = 0.0
_jwks_uri_cache = ""
_jwks_uri_at = 0.0
# Clock-skew allowance for exp/nbf (Bot Framework guidance: 5 minutes).
_JWT_LEEWAY_SECS = 300

# Synthetic thread_ts namespace so Teams conversations can never collide with
# Slack thread_ts (dotted floats) or web-chat (vulcan-chat-*). Mirrors the
# chat.py convention.
THREAD_PREFIX = "vulcan-teams-"
# storage.py enforces CHECK constraints on thread_kind/task_kind that don't yet
# include a 'teams' value and we may not edit storage.py from here, so reuse the
# closest existing kinds (a Claude-brain DM turn). Teams turns are distinguished
# purely by the synthetic thread_ts PREFIX. Adding dedicated 'teams_*' values is
# a one-line storage.py migration.
THREAD_KIND = "echo_dm"
TASK_KIND = "dm_claude"

# Sensitivity gate on/off, same env switch the Slack surface honors.
SENSITIVITY_GATE_ENABLED = setting("SENSITIVITY_GATE", "1") != "0"

# The Claude SDK backend returns empty when run as root inside the web app's asyncio
# server (same constraint the web surface hit). So in production we run the
# brain in a fresh subprocess AS THE SERVICE USER (neo.web.teams_worker). Tests set
# this to run inline so they can stub runner.run and observe the reply.
_RUN_BRAIN_INLINE = os.environ.get("TEAMS_RUN_BRAIN_INLINE", "") not in ("", "0")


# --------------------------------------------------------------------------
# Lazy brain imports (same pattern as chat.py / approvals.py)
# --------------------------------------------------------------------------
def _brain_modules():
    """Import the shared brain + reuse modules lazily.

    Imported at call time so a brain import problem cannot break module load
    for the Teams routes. Returns a dict of the pieces we need.
    """
    from neo.core import connections  # noqa: WPS433
    from neo.core import runner  # noqa: WPS433
    from neo.core import sensitivity  # noqa: WPS433
    from neo.core.shared_prompts import build_slack_prompt  # noqa: WPS433

    return {
        "connections": connections,
        "runner": runner,
        "sensitivity": sensitivity,
        "build_slack_prompt": build_slack_prompt,
    }


def _thread_ts(conversation_id: str) -> str:
    # Teams conversation ids contain ':' and ';' — keep them, the prefix is what
    # guarantees no collision with Slack/web keys.
    return f"{THREAD_PREFIX}{conversation_id}"


def _workspace_for(conversation_id: str) -> Path:
    from neo.core import paths as _paths
    base = _paths.workspace_base()
    base.mkdir(parents=True, exist_ok=True)
    # sanitize for the filesystem (Teams ids carry ':' ';' '=' '@')
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in conversation_id)
    return base / f"vulcan-teams-{safe[:120]}"


# --------------------------------------------------------------------------
# Inbound JWT (STRUCTURAL check only — signature verification deferred)
# --------------------------------------------------------------------------
def _b64url_json(segment: str) -> dict:
    pad = "=" * (-len(segment) % 4)
    return json.loads(base64.urlsafe_b64decode(segment + pad).decode())


def validate_inbound_jwt(auth_header: Optional[str]) -> tuple[bool, str]:
    """STRUCTURAL pre-check of the Bot Framework Authorization bearer.

    Cheap rejection before any network work: a bearer must be present, have
    three segments, a decodable payload, an unexpired ``exp`` and (when set) an
    ``aud`` equal to our app id. This is NOT authentication on its own —
    ``authenticate_inbound`` always follows it with ``verify_signature``.
    With no ``TEAMS_BOT_APP_ID`` configured it refuses (fail closed).
    """
    if not TEAMS_BOT_APP_ID:
        return False, "no app id configured"
    if not auth_header or not auth_header.lower().startswith("bearer "):
        return False, "missing bearer token"
    token = auth_header.split(" ", 1)[1].strip()
    parts = token.split(".")
    if len(parts) != 3 or not all(parts):
        return False, "malformed jwt"
    try:
        payload = _b64url_json(parts[1])
    except Exception:  # noqa: BLE001
        return False, "undecodable jwt payload"
    if not isinstance(payload, dict):
        return False, "undecodable jwt payload"
    exp = payload.get("exp")
    if isinstance(exp, (int, float)) and exp + _JWT_LEEWAY_SECS < int(time.time()):
        return False, "expired jwt"
    aud = payload.get("aud")
    if aud and aud != TEAMS_BOT_APP_ID:
        return False, "aud mismatch"
    return True, "structural-ok"


def _jwks_uri() -> str:
    """Resolve (and cache) the Bot Framework jwks_uri from its OpenID config."""
    global _jwks_uri_cache, _jwks_uri_at
    if _jwks_uri_cache and time.time() - _jwks_uri_at < _JWKS_TTL_SECS:
        return _jwks_uri_cache
    req = urllib.request.Request(_BF_OPENID_CONFIG, method="GET")
    with urllib.request.urlopen(req, timeout=15) as resp:
        meta = json.loads(resp.read().decode())
    uri = meta.get("jwks_uri")
    if not uri or not str(uri).startswith("https://"):
        raise RuntimeError("Bot Framework openid config missing jwks_uri")
    _jwks_uri_cache = uri
    _jwks_uri_at = time.time()
    return uri


def _get_jwk_client():
    global _jwk_client, _jwk_client_at
    if _jwk_client is None or time.time() - _jwk_client_at > _JWKS_TTL_SECS:
        from jwt import PyJWKClient  # noqa: WPS433

        _jwk_client = PyJWKClient(_jwks_uri(), lifespan=_JWKS_TTL_SECS)
        _jwk_client_at = time.time()
    return _jwk_client


def verify_token(token: str) -> tuple[bool, str, dict]:
    """Verify the inbound bearer's RS256 signature against the BF JWKS.

    Checks signature, ``exp``/``nbf`` (with clock-skew leeway), audience (== our
    app id) and issuer. Returns ``(ok, reason, claims)`` and fails CLOSED — any
    exception (network, key miss, bad signature, ``alg: none``) returns False so
    a forged token can't reach the brain.
    """
    if not TEAMS_BOT_APP_ID:
        return False, "no app id configured — cannot verify audience", {}
    try:
        import jwt  # noqa: WPS433

        signing_key = _get_jwk_client().get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=TEAMS_BOT_APP_ID,
            leeway=_JWT_LEEWAY_SECS,
            options={"require": ["exp", "aud", "iss"], "verify_signature": True},
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"signature verification failed: {type(exc).__name__}", {}
    # Issuer is enforced manually for cross-version PyJWT compatibility.
    iss = claims.get("iss", "")
    if iss not in _BF_VALID_ISSUERS:
        return False, f"issuer not trusted: {iss!r}", {}
    return True, "signature-ok", claims


def verify_signature(token: str) -> tuple[bool, str]:
    """``verify_token`` without the claims (kept for callers/tests)."""
    ok, reason, _claims = verify_token(token)
    return ok, reason


def authenticate_inbound_claims(auth_header: Optional[str]) -> tuple[bool, str, dict]:
    """Full inbound auth — structural pre-check, then real signature
    verification. There is no bypass and no dev mode: anything short of a
    Bot-Framework-signed token for OUR app id is refused."""
    ok, reason = validate_inbound_jwt(auth_header)
    if not ok:
        return False, reason, {}
    token = (auth_header or "").split(" ", 1)[1].strip()
    return verify_token(token)


def authenticate_inbound(auth_header: Optional[str]) -> tuple[bool, str]:
    """``authenticate_inbound_claims`` without the claims."""
    ok, reason, _claims = authenticate_inbound_claims(auth_header)
    return ok, reason


# --------------------------------------------------------------------------
# Activity parsing + mention detection
# --------------------------------------------------------------------------
def is_bot_mentioned(activity: dict, bot_app_id: str) -> bool:
    """True iff the Activity @mentions THIS bot.

    Teams encodes an @mention as an entity::

        {"type": "mention",
         "mentioned": {"id": "<bot id>", "name": "Neo"},
         "text": "<at>Neo</at>"}

    The bot's id in a mention is typically ``28:<app-id>`` (the channel-account
    id) but can also be the bare app id, so we match if the app id appears in
    the mentioned id. Respond ONLY when this returns True — the Teams analogue
    of Slack's tag-only rule.
    """
    if not bot_app_id:
        # Can't positively identify ourselves → safest is to NOT respond
        # (avoid replying to every message). Tests pass an explicit id.
        return False
    for ent in activity.get("entities", []) or []:
        if not isinstance(ent, dict):
            continue
        if ent.get("type") != "mention":
            continue
        mentioned = ent.get("mentioned") or {}
        mid = str(mentioned.get("id", ""))
        if bot_app_id and bot_app_id in mid:
            return True
    return False


def strip_mentions(activity: dict) -> str:
    """Return the message text with the bot's ``<at>…</at>`` mention removed.

    Teams puts the literal mention markup in ``text`` and the markup string in
    each mention entity's ``text``. We remove every mention entity's literal,
    then collapse whitespace — leaving just what the user actually asked.
    """
    text = activity.get("text", "") or ""
    for ent in activity.get("entities", []) or []:
        if isinstance(ent, dict) and ent.get("type") == "mention":
            literal = ent.get("text")
            if literal:
                text = text.replace(literal, "")
    # Also strip any leftover bare <at>…</at> tags defensively.
    import re

    text = re.sub(r"<at>.*?</at>", "", text)
    return " ".join(text.split()).strip()


_AAD_ID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_NON_TENANTS = {"", "common", "organizations", "consumers", "botframework.com"}
# aadObjectId -> (fetched_at, email-or-None). Directory answers are cached for
# an hour so a chatty conversation doesn't hit Graph on every message.
_AAD_EMAIL_CACHE: dict[str, tuple[float, Optional[str]]] = {}
_AAD_EMAIL_TTL_SECS = 3600


def sender_identity(activity: dict) -> tuple[str, str]:
    """``(aadObjectId, tenant_id)`` of the Activity's sender.

    These are the fields the Bot Framework stamps itself. The body's
    ``from.email`` / ``userPrincipalName`` / ``channelData.email`` are NOT read:
    the sender controls them, so they must never pick the requester."""
    frm = activity.get("from") or {}
    cd = activity.get("channelData") or {}
    tenant = (cd.get("tenant") or {}).get("id") or (
        activity.get("conversation") or {}).get("tenantId") or ""
    return str(frm.get("aadObjectId") or "").strip(), str(tenant).strip()


def _org_tenant_id() -> str:
    """The org's own Entra tenant id: TEAMS_BOT_TENANT_ID, else the org's
    Microsoft sign-in app. Empty (→ every sender dropped) when unknown."""
    t = TEAMS_BOT_TENANT_ID.strip()
    if not t:
        try:
            from neo.core import conn_providers as _cp  # noqa: WPS433

            t = str(_cp.signin_app("microsoft").tenant or "").strip()
        except Exception:  # noqa: BLE001
            t = ""
    return "" if t.lower() in _NON_TENANTS else t.lower()


def _directory_email(aad_object_id: str) -> Optional[str]:
    """The directory's mail / UPN for an org AAD object id, or None."""
    now = time.time()
    hit = _AAD_EMAIL_CACHE.get(aad_object_id)
    if hit and now - hit[0] < _AAD_EMAIL_TTL_SECS:
        return hit[1]
    email: Optional[str] = None
    try:
        from neo.domain import ms_graph  # type: ignore  # noqa: WPS433

        u = ms_graph.GraphClient()._graph_call(
            "GET",
            f"/users/{urllib.parse.quote(aad_object_id, safe='')}"
            "?$select=id,mail,userPrincipalName",
        ) or {}
        if str(u.get("id") or "").lower() == aad_object_id.lower():
            raw = (u.get("mail") or u.get("userPrincipalName") or "").strip().lower()
            email = raw if ("@" in raw and "#ext#" not in raw) else None
    except Exception as exc:  # noqa: BLE001 — unresolvable = drop, never guess
        log.warning("teams: directory lookup failed: %s", type(exc).__name__)
        return None  # don't cache transient failures
    _AAD_EMAIL_CACHE[aad_object_id] = (now, email)
    return email


def resolve_sender(activity: dict) -> tuple[Optional[str], str]:
    """Map the sender to a known person: ``(email, reason)``; email None =
    drop the message. Fails closed on every branch."""
    aad, tenant = sender_identity(activity)
    if not aad:
        return None, "no aadObjectId"
    if not _AAD_ID_RE.fullmatch(aad):
        return None, "malformed aadObjectId"
    org_tenant = _org_tenant_id()
    if not org_tenant:
        return None, "org tenant unknown"
    if tenant.lower() != org_tenant:
        return None, "sender tenant is not the org tenant"
    email = _directory_email(aad)
    if not email:
        return None, "aadObjectId not mapped to a directory user"
    return email, "directory"


# --------------------------------------------------------------------------
# Outbound: Bot Framework connector
# --------------------------------------------------------------------------
def _get_connector_token() -> Optional[str]:
    """Client-credentials bearer for the Bot Framework connector.

    Returns None (with a warning) if creds are missing — callers then skip the
    post rather than crash, so the inbound decision path stays testable.
    """
    if not (TEAMS_BOT_APP_ID and TEAMS_BOT_APP_PASSWORD):
        log.warning("teams: TEAMS_BOT_APP_ID/PASSWORD unset — cannot post reply")
        return None
    from urllib.parse import urlencode

    data = urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": TEAMS_BOT_APP_ID,
            "client_secret": TEAMS_BOT_APP_PASSWORD,
            "scope": _BF_SCOPE,
        }
    ).encode()
    req = urllib.request.Request(
        _bf_token_url(),
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode())
        return body.get("access_token")
    except Exception:  # noqa: BLE001
        log.exception("teams: connector token fetch failed")
        return None


def is_teams_service(service_url: Any) -> bool:
    """Is this one of Microsoft's own Teams hosts? Every call to it carries
    the bot's key, so an address a person types is checked here. (An address
    from Teams itself is checked against its signed token.)"""
    try:
        u = urllib.parse.urlsplit(service_url)
        host = (u.hostname or "").lower()
        return (u.scheme == "https" and u.port in (None, 443) and not u.username
                and bool(re.fullmatch(r"[a-z0-9.-]+", host))
                and (host in ("smba.trafficmanager.net", "smba.teams.microsoft.com")
                     or host.endswith((".teams.microsoft.com", ".teams.microsoft.us",
                                       ".botframework.com", ".botframework.us"))))
    except (ValueError, TypeError, AttributeError):
        return False


def send_typing(service_url: str, conversation_id: str) -> bool:
    """Post a ``typing`` activity so the user sees Neo "working…" during the
    10–30s brain run. Best-effort; failures are swallowed."""
    bearer = _get_connector_token()
    if not bearer or not (service_url and conversation_id):
        return False
    url = (
        service_url.rstrip("/")
        + f"/v3/conversations/{urllib.parse.quote(conversation_id)}/activities"
    )
    req = urllib.request.Request(
        url,
        data=json.dumps({"type": "typing"}).encode(),
        headers={
            "Authorization": f"Bearer {bearer}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except Exception:  # noqa: BLE001
        return False


def conversation_members(
    service_url: str, conversation_id: str, *, token: Optional[str] = None,
) -> list:
    """Roster for a Teams conversation: [{id, name, ...}] via the connector.
    Used to turn @Name into a REAL mention entity (an actual ping). Best-effort
    — returns [] on any failure so posting never breaks over roster lookup."""
    bearer = token or _get_connector_token()
    if not (bearer and service_url and conversation_id):
        return []
    url = (
        service_url.rstrip("/")
        + f"/v3/conversations/{urllib.parse.quote(conversation_id)}/members"
    )
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {bearer}"}, method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read() or b"[]")
        return body if isinstance(body, list) else (body.get("value") or [])
    except Exception:  # noqa: BLE001
        log.debug("teams: conversation_members failed", exc_info=True)
        return []


_AT_RE = re.compile(r"@([A-Za-z][\w.\-']*(?:\s+[A-Za-z][\w.\-']*)?)")


def _resolve_mentions(text: str, members: list) -> tuple[str, list]:
    """Convert @Name tokens into real Teams mention entities for matching
    channel members (so they get pinged). Returns (new_text, entities).
    Unmatched @names (e.g. people external to the channel) stay plain text —
    that was the limitation: Neo could type "@a teammate" but it never pinged.
    """
    if not text or not members:
        return text, []
    by_name: dict[str, tuple[str, str]] = {}
    for m in members:
        nm = (m.get("name") or "").strip()
        mid = m.get("id")
        if not (nm and mid):
            continue
        by_name.setdefault(nm.lower(), (mid, nm))
        by_name.setdefault(nm.split()[0].lower(), (mid, nm))  # first-name match
        # First ALPHABETIC token too: guests often have dotted display names
        # ('robin.abel'), which a plain split() never matched against @Robin —
        # the mention silently degraded to plain text (no ping).
        alpha = re.match(r"[A-Za-z]+", nm)
        if alpha:
            by_name.setdefault(alpha.group(0).lower(), (mid, nm))
    entities: list = []
    seen: set = set()

    def _repl(match: "re.Match") -> str:
        raw = match.group(1).strip()
        hit = by_name.get(raw.lower()) or by_name.get(raw.split()[0].lower())
        if not hit:
            return match.group(0)  # leave plain — can't ping a non-member
        mid, nm = hit
        at = f"<at>{nm}</at>"
        if (mid, nm) not in seen:
            entities.append({"type": "mention", "text": at, "mentioned": {"id": mid, "name": nm}})
            seen.add((mid, nm))
        return at

    return _AT_RE.sub(_repl, text), entities


def post_activity(
    service_url: str,
    conversation_id: str,
    text: str,
    *,
    reply_to_id: Optional[str] = None,
    token: Optional[str] = None,
    members: Optional[list] = None,
) -> Optional[str]:
    """POST a message Activity; return the created activity id (for later
    update), or None on failure. When ``members`` (the channel roster) is given,
    @Name tokens are upgraded to real mention entities (a ping)."""
    bearer = token or _get_connector_token()
    if not bearer:
        return None
    url = (
        service_url.rstrip("/")
        + f"/v3/conversations/{urllib.parse.quote(conversation_id)}/activities"
    )
    entities: list = []
    if members:
        text, entities = _resolve_mentions(text, members)
    payload: dict[str, Any] = {"type": "message", "text": text}
    if entities:
        payload["entities"] = entities
    if reply_to_id:
        payload["replyToId"] = reply_to_id
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {bearer}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            if not (200 <= resp.status < 300):
                return None
            body = json.loads(resp.read() or b"{}")
            return body.get("id")
    except Exception:  # noqa: BLE001
        log.exception("teams: post_activity failed")
        return None


def update_activity(
    service_url: str,
    conversation_id: str,
    activity_id: str,
    text: str,
    *,
    token: Optional[str] = None,
    members: Optional[list] = None,
) -> bool:
    """PUT to edit an existing message Activity in place (so a "working on it…"
    placeholder becomes the final answer — the only way to show progress in a
    channel, where typing indicators don't render). Returns True on 2xx.
    ``members`` upgrades @Name tokens to real mention entities (a ping)."""
    bearer = token or _get_connector_token()
    if not bearer or not activity_id:
        return False
    url = (
        service_url.rstrip("/")
        + f"/v3/conversations/{urllib.parse.quote(conversation_id)}"
        + f"/activities/{urllib.parse.quote(activity_id)}"
    )
    entities: list = []
    if members:
        text, entities = _resolve_mentions(text, members)
    body: dict[str, Any] = {"type": "message", "text": text}
    if entities:
        body["entities"] = entities
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {bearer}",
            "Content-Type": "application/json",
        },
        method="PUT",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return 200 <= resp.status < 300
    except Exception:  # noqa: BLE001
        log.exception("teams: update_activity failed")
        return False


def ensure_personal_conversation(
    service_url: str, user_id: str, tenant_id: str,
    *, bot_id: Optional[str] = None, token: Optional[str] = None,
) -> Optional[str]:
    """Open (or get) the bot's 1:1 conversation with a user, returning its
    conversation id — the private DM where Neo confirms + refines a group post
    with the requester. Silent (creates no message). Bot Framework
    ``POST /v3/conversations`` is idempotent per (bot, member, tenant), so it
    doubles as 'get'. Returns None on failure."""
    bearer = token or _get_connector_token()
    if not (bearer and service_url and user_id):
        return None
    payload: dict[str, Any] = {
        "bot": {"id": bot_id or TEAMS_BOT_APP_ID},
        "members": [{"id": user_id}],
        "isGroup": False,
    }
    if tenant_id:
        payload["channelData"] = {"tenant": {"id": tenant_id}}
        payload["tenantId"] = tenant_id
    req = urllib.request.Request(
        service_url.rstrip("/") + "/v3/conversations",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {bearer}",
                 "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read() or b"{}")
        # The connector returns {id} (the 1:1 conversation) — sometimes as `id`,
        # sometimes nested. Prefer the explicit conversation id.
        return body.get("id") or (body.get("conversation") or {}).get("id")
    except Exception:  # noqa: BLE001
        log.exception("teams: ensure_personal_conversation failed")
        return None


def delete_activity(
    service_url: str, conversation_id: str, activity_id: str,
    *, token: Optional[str] = None,
) -> bool:
    """DELETE a message Activity via the connector. A bot can delete activities
    it sent — this is how a 🗑️ reaction on one of Neo's posts removes it.
    Returns True on 2xx (incl. 204). Best-effort; False on any failure."""
    bearer = token or _get_connector_token()
    if not (bearer and conversation_id and activity_id):
        return False
    url = (
        service_url.rstrip("/")
        + f"/v3/conversations/{urllib.parse.quote(conversation_id)}"
        + f"/activities/{urllib.parse.quote(activity_id)}"
    )
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {bearer}"}, method="DELETE",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return 200 <= resp.status < 300
    except Exception:  # noqa: BLE001
        log.exception("teams: delete_activity failed")
        return False


def delete_teams_thread(
    service_url: str, conversation_id: str, *, team_group_id: Optional[str] = None,
) -> dict:
    """Soft-delete an ENTIRE Teams channel thread (root + every reply) via Graph,
    with a connector fallback for Neo's own posts. Shared by the 🗑️ reaction and
    the web "delete connected thread" cascade. Returns {deleted, failed, of}.
    Recoverable (Teams soft delete). No-op-ish (of=0) if it can't resolve the
    thread/team."""
    channel_id = conversation_id.split(";")[0]
    root_id = (conversation_id.split("messageid=")[-1]
               if "messageid=" in conversation_id else None)
    if not root_id:
        return {"deleted": 0, "failed": 0, "of": 0, "reason": "no-root"}
    from neo.domain.ms_graph import GraphClient, GraphAPIError
    gc = GraphClient()
    team_id = team_group_id
    if not team_id:
        try:
            team_id = gc.find_team_for_channel(channel_id)
        except Exception:  # noqa: BLE001
            team_id = None
    if not team_id:
        return {"deleted": 0, "failed": 0, "of": 0, "reason": "no-team"}
    msgs = gc.channel_thread_message_ids(team_id, channel_id, root_id)
    deleted, failed = 0, 0
    for m in msgs:
        mid = m.get("id")
        try:
            gc.soft_delete_channel_message(team_id, channel_id, mid)
            deleted += 1
        except GraphAPIError:
            if m.get("is_bot") and delete_activity(service_url, conversation_id, mid):
                deleted += 1
            else:
                failed += 1
                log.warning("teams: could not delete message %s in thread", mid)
    log.info("teams: delete_teams_thread root=%s deleted=%d failed=%d",
             root_id, deleted, failed)
    return {"deleted": deleted, "failed": failed, "of": len(msgs)}


def post_reply(
    service_url: str,
    conversation_id: str,
    text: str,
    *,
    reply_to_id: Optional[str] = None,
    token: Optional[str] = None,
    members: Optional[list] = None,
) -> bool:
    """POST a message Activity back to the conversation via the connector.
    Returns True on a 2xx. Thin wrapper over ``post_activity``."""
    return post_activity(
        service_url, conversation_id, text,
        reply_to_id=reply_to_id, token=token, members=members,
    ) is not None


# --------------------------------------------------------------------------
# Brain + sensitivity pipeline (mirrors bot.py / chat.py)
# --------------------------------------------------------------------------
def _run_brain_subprocess(params: dict) -> dict:
    """Run the brain in a fresh subprocess AS THE echo USER; return
    ``{reply, session_id, error}``.

    The SDK backend returns empty when run as root inside the web app, so — exactly
    like ``neo.web.neo_worker`` for the web surface — we shell out to
    ``neo.web.teams_worker`` which runs as the service user and prints a JSON result.
    """
    import os
    import subprocess
    import sys
    import tempfile

    from neo.web.teams_worker import RESULT_MARKER

    popen_kwargs: dict = {}
    try:
        import pwd

        from neo.core.paths import service_pw

        pw = service_pw()  # echo before neo_home_cutover, neo after
        popen_kwargs = {"user": pw.pw_uid, "group": pw.pw_gid}
    except (KeyError, ImportError):
        pass  # off-host: run as current user

    fd, params_path = tempfile.mkstemp(suffix=".json", dir="/tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(params, f)
        os.chmod(params_path, 0o644)  # the echo-user child must read it
        env = dict(os.environ)
        from neo.core.paths import service_home
        env["HOME"] = service_home()
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "neo.web.teams_worker", params_path],
                cwd=_REPO_DIR,
                env=env,
                capture_output=True,
                text=True,
                timeout=180,
                **popen_kwargs,
            )
        except subprocess.TimeoutExpired:
            return {"reply": "", "session_id": "", "error": "brain timed out"}
    finally:
        try:
            os.unlink(params_path)
        except OSError:
            pass

    out = proc.stdout or ""
    if RESULT_MARKER in out:
        tail = out.split(RESULT_MARKER, 1)[1].strip()
        try:
            parsed = json.loads(tail.splitlines()[0])
            if parsed.get("error"):
                # Surface the SDK's stderr so a tool/MCP crash is diagnosable.
                log.warning(
                    "teams: brain error=%s stderr_tail=%s",
                    parsed["error"], (proc.stderr or "")[-1200:],
                )
            return parsed
        except (ValueError, IndexError):
            pass
    log.warning(
        "teams: worker produced no parseable result rc=%s stderr=%s",
        proc.returncode, (proc.stderr or "")[-1200:],
    )
    return {"reply": "", "session_id": "", "error": "no result from worker"}


import re as _re

# The brain tags a group reply that SENDS/COMMITS on the requester's behalf with this
# marker so we can hold it for approval; plain answers omit it and post freely.
_SEND_ACT_RE = _re.compile(r"\[HOLD:\s*send\s*/\s*act\]", _re.I)


def _extract_send_act(reply: Optional[str]):
    """Strip the [HOLD: send/act] marker; return (clean_reply, was_tagged)."""
    if not reply:
        return reply, False
    if not _SEND_ACT_RE.search(reply):
        return reply, False
    clean = _SEND_ACT_RE.sub("", reply).strip() or "(no reply)"
    return clean, True


#: What a chat message with an approve link shows of a post at most.
_LINK_SHOWS = 2500


def _hold_teams_send_act(
    *, store, mods, cfg, reply, request_text, sender, task_number,
    conversation_id, service_url, reply_to_id, now_ts, requester_email=None,
) -> bool:
    """Park a send/act reply for approval and deliver per the channel config
    (approve/deny link via Slack DM, and/or an in-app approval card). Returns
    True once the reply is parked. Best-effort on delivery."""
    import json as _json

    request_id = f"teams-{task_number}-{now_ts}"
    post_ctx = _json.dumps({
        "service_url": service_url,
        "conversation_id": conversation_id,
        "reply_to_id": reply_to_id,
    })
    try:
        store.create_pending_approval(
            request_id=request_id, channel_id=conversation_id,
            thread_ts=str(reply_to_id or conversation_id),
            requester_id=(requester_email or sender or "unknown"), owner_id=LEGACY_PRIMARY_AUTHOR,
            request_text=(request_text or "")[:2000], held_reply=reply,
            now=now_ts, surface="teams", post_ctx_json=post_ctx,
            task_number=task_number,
        )
    except Exception:  # noqa: BLE001
        log.exception("teams: failed to park send/act approval")
        return False

    whole = (reply or "").strip()      # a yes posts all of it
    cut = len(whole) > _LINK_SHOWS
    if cfg.get("deliver_link"):
        try:
            from neo.core import approvals  # noqa: WPS433
            from neo.channels.slack import slack_api  # noqa: WPS433

            token = approvals.mint_token(request_id)
            approve_url, deny_url = approvals.approval_urls(token)
            from neo.domain import org_people  # noqa: WPS433

            # The primary user, by configured Slack id (else email) — not a
            # name lookup of one deployment's owner.
            primary = (org_people.slack_primary_user_id()
                       or org_people.primary_email())
            shown = whole[:_LINK_SHOWS].replace("\n", "\n> ")
            if cut:
                from neo.core import org_config  # noqa: WPS433
                say_yes = (
                    "✂️ This is only the beginning of it. Read all of it and "
                    "approve it in the app: "
                    f"{org_config.public_base_url().rstrip('/')}/app/tasks/{task_number}")
            else:
                say_yes = f"✅ Approve: {approve_url}"
            slack_api.send_dm(primary, (
                "🟡 *Neo wants to post to a Teams group — approve first:*\n\n"
                f"> {shown}\n\n"
                f"{say_yes}\n🚫 Deny: {deny_url}"
            ))
        except Exception:  # noqa: BLE001
            log.exception("teams: approval-link DM failed")
    if cfg.get("deliver_card") or cut:
        try:
            from .tasks import approver_of  # noqa: WPS433 (circular)
            store.append_vulcan_message(
                task_number=task_number, author="echo", source="teams",
                kind="action_confirm", action_id=request_id,
                body=("Approve this Teams post?\n\n" + whole), now=now_ts,
                audience=approver_of(None),
            )
        except Exception:  # noqa: BLE001
            log.exception("teams: approval-card append failed")
    return True


def _run_brain_and_gate(
    *, mods: dict, text: str, conversation_id: str, sender: Optional[str], store,
    conv_type: str = "", service_url: str = "", reply_to_id: Optional[str] = None,
    channel_name: Optional[str] = None, team_group_id: Optional[str] = None,
) -> Optional[str]:
    """Map sender→person, run the brain, apply the sensitivity gate.

    Returns the final text to post, or None if the gate blocked/held the reply
    (in which case the caller posts a short notice instead). Mirrors the
    bot.py flow: block → refuse, ask_owner → hold (notice), share → redact+post.
    """
    connections = mods["connections"]
    runner = mods["runner"]
    sensitivity = mods["sensitivity"]
    build_slack_prompt = mods["build_slack_prompt"]

    # sender → canonical person (same registry as Slack/voice).
    # IDENTITY LAYER: the Teams sender goes through the
    # full resolver — email/UPN senders are lowercased + ALIAS-MAPPED
    # (user_aliases, e.g. a secondary address → the org login) and pooled
    # via the identity registry; a bare AAD object id resolves to None (fail
    # closed) and keeps the raw-sender fallbacks below, exactly as before.
    canon = None
    if sender:
        try:
            from neo.core import identity as _identity
            canon = _identity.resolve_identity(teams_sender=sender, store=store)
        except Exception:  # noqa: BLE001 — resolver failure = pre-layer behavior
            canon = None
        if canon is None:
            canon = connections.canonical_user(email=sender) if "@" in sender else None
    requester_is_owner = bool(canon) and connections.is_primary(canon)
    # Trusted org member? (in the users table). Members are colleagues, not
    # external strangers — the gate posts their internal answers (PII-redacted)
    # instead of blocking with "I can't share that here".
    requester_is_member = False
    if not requester_is_owner:
        for _cand in (canon, sender):
            try:
                if _cand and store.get_user((_cand or "").strip().lower()):
                    requester_is_member = True
                    break
            except Exception:  # noqa: BLE001
                pass

    thread_ts = _thread_ts(conversation_id)
    now_ts = int(time.time())
    user_id = canon or sender or "teams-user"

    # Remember how to post BACK into this Teams thread, so a reply later composed
    # in web/Slack mirrors here (bidirectional multi-channel thread sync). The
    # conversation_id is already thread-anchored; reply_to_id is the thread root.
    try:
        if service_url and conversation_id:
            store.set_teams_ctx(
                thread_ts, conversation_id, service_url,
                reply_to_id=reply_to_id, team_group_id=team_group_id,
                now=now_ts,
            )
    except Exception:  # noqa: BLE001 — best-effort, never break the reply path
        log.debug("teams: set_teams_ctx failed", exc_info=True)

    candidate_uuid = str(uuid.uuid4())
    session_uuid, was_created = store.get_or_create_session(
        thread_ts,
        channel_id="vulcan-teams",
        user_id=user_id,
        now=now_ts,
        default_session_uuid=candidate_uuid,
        thread_kind=THREAD_KIND,
    )
    # Run FRESH every turn, never --resume. The CLI/SDK can't reliably reattach
    # a prior conversation by uuid (same "No conversation found" issue the web
    # surface hit) — a stale/phantom session yields an EMPTY reply. Continuity
    # via injected history is a follow-up; a working answer comes first.
    _ = was_created
    resume = False

    # OWNERSHIP POLICY (identity layer, audit-verified):
    # no owner_email is passed here ON PURPOSE — Teams tasks default to the
    # primary user. The audit found 0 misattributed Teams tasks (the 12
    # "unknown" rows were an early per-message-minting bug, since fixed).
    # The sender IS resolved via identity.resolve_identity + aliases above
    # (canon), which drives the born-shared participant row + the gate;
    # flipping ownership to `canon` is a future policy decision, not a bug.
    # Dedup key MUST be stable per Teams conversation, else every message mints
    # a new task (get_or_create_task keys on conversation_id + local_task_id).
    # Both were wrong before: conversation_id was the constant "vulcan-teams" and
    # local_task_id was str(now_ts) (unique per message) → a task per message AND
    # no shared thread for history. Use thread_ts for both → one task per chat.
    task_number, _ = store.get_or_create_task(
        thread_ts=thread_ts,
        session_uuid=session_uuid,
        conversation_id=thread_ts,
        local_task_id=thread_ts,
        user_message=text[:500],
        now=now_ts,
        task_kind=TASK_KIND,
    )

    # BORN-SHARED: a GROUP Teams conversation ("19:…" ids —
    # group chats + channels; personal chats are "a:…") that engages Neo is
    # multi-user by nature: each human speaking becomes a participant of the
    # task. Senders arrive as email/UPN when the client provides one, else an
    # AAD object id — resolve ids to mail via delegated Graph, best-effort.
    try:
        if str(conversation_id).startswith("19:") and sender:
            _email = sender.strip().lower() if "@" in sender else None
            if _email is None:
                try:
                    import sys as _sys
                    from neo.domain import ms_graph  # type: ignore
                    import urllib.parse as _up
                    _u = ms_graph.GraphClient()._graph_call(
                        "GET",
                        f"/users/{_up.quote(str(sender), safe='')}"
                        f"?$select=mail,userPrincipalName",
                    ) or {}
                    _email = ((_u.get("mail") or _u.get("userPrincipalName") or "")
                              .strip().lower() or None)
                except Exception:  # noqa: BLE001 — directory lookup is optional
                    _email = None
            if _email and store.share_task(task_number, _email, shared_by="echo", via="teams-thread"):
                log.info("task-share: task=%s + %s (teams group thread)", task_number, _email)
    except Exception as e:  # noqa: BLE001 — sharing never blocks the turn
        log.warning("teams born-shared failed task=%s err=%s", task_number, e)

    # Register this thread's connected channels (multi-channel bus): teams (this
    # conversation) + web (the task). Lets the Neo UI list them + lets a reply
    # from any surface fan out here. Best-effort.
    try:
        store.connect_channel(
            thread_ts, "teams",
            {"conversation_id": conversation_id, "service_url": service_url,
             "reply_to_id": reply_to_id},
            added_by=sender, now=now_ts,
        )
        store.connect_channel(
            thread_ts, "web", {"task_number": task_number}, now=now_ts,
        )
    except Exception:  # noqa: BLE001
        log.debug("teams: connect_channel failed", exc_info=True)

    # Persist this user turn, then run FRESH with the thread's prior history
    # injected into the prompt (we never --resume — see note above). This is
    # what gives the Teams thread multi-turn memory.
    # Attribute to the REAL sender: owner -> the legacy author label, a known teammate -> their
    # display name, else the raw address — so a Teams message shows who actually
    # spoke instead of collapsing every non-owner to the owner. Mirrors
    # slack_api.resolve_display_author for the email-keyed Teams identity.
    _author = LEGACY_PRIMARY_AUTHOR
    if not requester_is_owner:
        _author = (canon or sender or "teammate")
        for _cand in (canon, sender):
            try:
                _u = store.get_user((_cand or "").strip().lower()) if _cand else None
            except Exception:  # noqa: BLE001
                _u = None
            if _u and (_u.get("name") or "").strip():
                # A users-table NAME is display text: never let it spell the
                # owner literal or an email.
                from neo.core.workspace_guard import safe_channel_author
                _author = safe_channel_author(_u["name"], _cand)
                break
    try:
        store.append_vulcan_message(
            task_number=task_number, author=_author, source="teams",
            body=text, now=now_ts,
        )
    except Exception:  # noqa: BLE001
        log.exception("teams: failed to persist user turn")
    try:
        from .tasks import _build_context_prompt
        prompt = _build_context_prompt(store, task_number, text)
    except Exception:  # noqa: BLE001
        prompt = text

    base_prompt = build_slack_prompt()
    # Teams group send/act approval: if THIS reply sends, commits, promises, or
    # acts on the requester's behalf toward the group (vs. just answering a question), end
    # your reply with the exact marker [HOLD: send/act] on its own line. It's
    # stripped before anything posts and routes the message to the requester for approval
    # first. Plain informational answers must NOT include it. Only relevant in
    # group chats/channels.
    if (conv_type or "").lower() != "personal":
        base_prompt += (
            "\n\n=== TEAMS GROUP SEND/ACT APPROVAL ===\n"
            "You are replying in a Teams GROUP. If your reply SENDS, COMMITS, "
            "PROMISES, or ACTS on the requester's behalf toward the group (e.g. agreeing "
            "to a deadline, confirming a decision, committing resources, "
            "answering another party on their behalf), END your reply with the "
            "marker [HOLD: send/act] on its own line — it is stripped and the "
            "message is held for the requester's approval before it posts. If you are "
            "just answering a factual question or giving information, do NOT add "
            "the marker; it posts immediately."
            "\n\nMENTIONS: to @mention / ping someone in THIS channel, write "
            "@Name (their first or full display name) — it becomes a real Teams "
            "@-mention that notifies them, but ONLY if they're a member of this "
            "channel. People external to the channel can't be pinged; refer to "
            "them by name without the @ and don't imply they were tagged."
        )
    # Each turn runs FRESH, so the session id is just a per-run label. Use a
    # UNIQUE one (not the conversation's stored session_uuid) so two messages
    # sent close together — which now share one task — don't collide on
    # "Session ID already in use". Likewise a per-run workspace so their task
    # logs don't clobber each other.
    run_uuid = str(uuid.uuid4())
    # Flat, per-run workspace directly under the (echo-owned) workspaces base —
    # NOT nested under the per-conversation dir, which may be root-owned from
    # the earlier inline-run era and would block the echo-user worker's mkdir.
    run_ws = _workspace_for(conversation_id).parent / f"vt-{run_uuid[:12]}"
    # Who this turn acts for: the resolved canonical email, or an email-shaped
    # sender. Nothing else is an identity; None lets runner fall back to the
    # thread row, which now fails closed for display names.
    _turn_requester_email = next(
        (c.strip().lower() for c in (canon, sender) if c and "@" in c), None)
    if _RUN_BRAIN_INLINE:
        # Test / off-host path: run in-process so runner.run can be stubbed.
        result = runner.run(
            prompt=prompt,
            workspace=run_ws,
            session_uuid=run_uuid,
            resume=resume,
            extra_flags=["--append-system-prompt", base_prompt],
            store=store,
            thread_ts=thread_ts,
            task_number=task_number,
            # The VERIFIED sender, so the self-mod guard and the turn's
            # principal key on them, not on a display-name thread row.
            requester_email=_turn_requester_email,
        )
        brain = {
            "reply": getattr(result, "final_text", None) or "",
            "session_id": getattr(result, "session_id", "") or "",
            "error": getattr(result, "error", None),
        }
    else:
        # Production: run AS THE echo USER in a subprocess (SDK is empty as root).
        brain = _run_brain_subprocess(
            {
                "prompt": prompt,
                "workspace": str(run_ws),
                "session_uuid": run_uuid,
                "resume": resume,
                "thread_ts": thread_ts,
                "task_number": task_number,
                "base_prompt": base_prompt,
                "requester_email": _turn_requester_email,
            }
        )
    if brain.get("error"):
        log.warning("teams: brain error: %s", brain["error"])
        # Never leave a channel placeholder stuck on "On it…" — give a clear,
        # friendly message the caller can act on instead of "(no reply)".
        if not (brain.get("reply") or "").strip():
            brain["reply"] = (
                "I couldn't finish that one just now — mind re-mentioning me? "
                "If it was a big ask, give me a moment and try again."
            )

    store.save_session(
        thread_ts=thread_ts,
        session_uuid=brain.get("session_id") or session_uuid,
        channel_id="vulcan-teams",
        user_id=user_id,
        now=int(time.time()),
        thread_kind=THREAD_KIND,
    )

    reply = (brain.get("reply") or "").strip() or "(no reply)"
    # Strip + record the tools-used + AI summary tags Neo declared.
    try:
        from .. import turn_meta
        reply, _tools, _summary, _title = turn_meta.extract(reply)
        reply = reply or "(no reply)"
        store.apply_turn_meta(task_number, tools=_tools, summary=_summary)
        if _title:
            try:
                _mc = len(store.list_vulcan_messages(task_number))
            except Exception:
                _mc = 1
            store.set_ai_title(task_number, _title, msg_count=_mc)
    except Exception:  # noqa: BLE001
        pass

    # --- send/act approval hold (group chats) ------------------------------
    # A reply the brain tagged [HOLD: send/act] is a commitment/send on the owner's
    # behalf — hold it for his approval before it posts to a group, per the
    # channel's settings. Plain answers (no tag) post normally. Personal 1:1
    # chats never hold. This is independent of the sensitivity gate below.
    reply, _is_send_act = _extract_send_act(reply)
    if _is_send_act and (conv_type or "").lower() != "personal":
        try:
            cfg = store.get_teams_channel_approval(conversation_id)
        except Exception:  # noqa: BLE001
            cfg = {"require_approval": False}
        if cfg.get("require_approval"):
            try:
                store.remember_teams_channel(conversation_id, channel_name)
            except Exception:  # noqa: BLE001
                pass
            held = _hold_teams_send_act(
                store=store, mods=mods, cfg=cfg, reply=reply, request_text=text,
                sender=sender, task_number=task_number,
                conversation_id=conversation_id, service_url=service_url,
                reply_to_id=reply_to_id, now_ts=now_ts,
                requester_email=_turn_requester_email,
            )
            if held:
                # Post a short in-chat notice; the real reply is parked.
                return (
                    "Got it drafted — holding this for approval before it "
                    "posts here. I'll send it as soon as it's approved."
                )
        # require_approval off → fall through and post normally.

    # --- sensitivity gate (multi-user) -------------------------------------
    # Shared verdict→action decision (neo.core.gate.evaluate); Teams performs
    # the delivery. Same decision as Slack — block → refuse, ask_owner → hold +
    # mint approval link, share → redact.
    if SENSITIVITY_GATE_ENABLED and not requester_is_owner:
        from neo.core.gate import evaluate as _gate_evaluate  # noqa: WPS433

        outcome = _gate_evaluate(
            request_text=text, reply=reply, requester_is_owner=False,
            requester_is_member=requester_is_member,
            enabled=True,
            # FOR the Teams sender whose reply is being screened.
            classify=functools.partial(sensitivity.classify,
                                       requester=canon, store=store),
            redact=sensitivity.redact_pii,
        )
        if outcome.action == "block":
            log.info("teams: sensitivity BLOCK sender=%s conv=%s", sender, conversation_id)
            return "I can't share that here."
        if outcome.action == "hold":
            log.info("teams: sensitivity HOLD sender=%s conv=%s", sender, conversation_id)
            # Mint the approval magic-link (same backbone as Slack/SMS/email).
            try:
                from neo.core import approvals  # noqa: WPS433

                # The link is the yes itself, so it never goes in the log.
                approvals.approval_urls(approvals.mint_token(f"teams-{task_number}-{now_ts}"))
                log.info("teams: approval links minted task=%s", task_number)
            except Exception:  # noqa: BLE001
                log.exception("teams: failed to mint approval link")
            return (
                "Let me check with the owner before I share that — I'll follow up."
            )
        # share (or owner/disabled) → post the possibly-redacted reply.
        reply = outcome.reply

    # Persist Neo's reply so the next turn's injected history includes it.
    try:
        store.append_vulcan_message(
            task_number=task_number, author="echo", source="teams",
            body=reply, now=int(time.time()),
        )
    except Exception:  # noqa: BLE001
        log.exception("teams: failed to persist echo turn")
    # Fan a Teams-origin reply out to the thread's OTHER connected channels
    # (e.g. Slack) — the reply already went to Teams (origin) + web (appended
    # above). Best-effort; lazy import avoids a teams<->tasks import cycle.
    try:
        from .tasks import mirror_to_channels
        _t = store.get_task(task_number)
        if _t:
            mirror_to_channels(store, dict(_t), reply, origin="teams")
    except Exception:  # noqa: BLE001
        log.debug("teams: cross-channel mirror skipped", exc_info=True)
    return reply


# --------------------------------------------------------------------------
# The webhook
# --------------------------------------------------------------------------
def _is_trash_reaction(rtype: str) -> bool:
    """Does this reaction type mean 'delete this'? Teams may deliver the trash
    emoji as a unicode char, a shortcode, or a named reaction depending on the
    client/version, so match liberally on the wastebasket glyph + trash words."""
    r = (rtype or "").strip().lower()
    if not r:
        return False
    if "🗑" in r:  # 🗑 / 🗑️ (with or without the variation selector)
        return True
    return any(k in r for k in ("wastebasket", "trash", "garbage", "rubbish")) or r in {
        "delete", "del",
    }


def _handle_reaction(activity: dict, store) -> JSONResponse:
    """A 🗑️ reaction deletes a thread. Reacting on one of Neo's posts in a
    channel thread removes the WHOLE thread (the root + every reply) — but only
    when the reactor is the thread's own author (you can delete your own thread,
    not someone else's). If we can't resolve the thread (group chat, 1:1, or no
    team id), we fall back to deleting just the reacted Neo message.

    NB: Teams delivers reaction events to a bot only for the bot's OWN messages,
    so the trigger message is always a Neo post; the gate is on the thread ROOT
    author, read from Graph."""
    reactions = activity.get("reactionsAdded") or []
    types = [(x.get("type") or "") for x in reactions]
    target_id = activity.get("replyToId")
    log.info("teams: messageReaction added=%s replyTo=%s", types, target_id)
    if not any(_is_trash_reaction(t) for t in types):
        return JSONResponse({"status": "ignored", "reason": "not-trash"})
    service_url = activity.get("serviceUrl", "")
    conversation_id = (activity.get("conversation") or {}).get("id", "")
    reactor_id = (activity.get("from") or {}).get("id")
    if not (service_url and conversation_id and target_id):
        return JSONResponse({"status": "ignored", "reason": "no-target"})

    channel_id = conversation_id.split(";")[0]
    root_id = (conversation_id.split("messageid=")[-1]
               if "messageid=" in conversation_id else None)
    ctx = {}
    try:
        ctx = store.get_teams_ctx(_thread_ts(conversation_id)) or {}
    except Exception:  # noqa: BLE001
        ctx = {}
    team_id = ctx.get("team_group_id")

    # Not a resolvable channel thread → just delete the reacted Neo message.
    if not root_id:
        ok = delete_activity(service_url, conversation_id, target_id)
        return JSONResponse({"status": "deleted" if ok else "delete-failed"})

    from neo.domain.ms_graph import GraphClient, GraphAPIError
    gc = GraphClient()
    if not team_id:
        try:
            team_id = gc.find_team_for_channel(channel_id)
        except Exception:  # noqa: BLE001
            team_id = None
    if not team_id:
        ok = delete_activity(service_url, conversation_id, target_id)
        return JSONResponse({"status": "deleted-single" if ok else "delete-failed",
                             "reason": "no-team"})

    # Gate: only the thread's own author can nuke the whole thread. Anyone else
    # (a guest, a colleague) can at most remove the Neo post they reacted on.
    msgs = gc.channel_thread_message_ids(team_id, channel_id, root_id)
    root = next((m for m in msgs if m.get("id") == root_id), None)
    root_author = (root or {}).get("author_id")
    if reactor_id and root_author and reactor_id != root_author:
        ok = delete_activity(service_url, conversation_id, target_id)
        log.info("teams: trash by non-author (%s vs root %s) — single delete %s",
                 reactor_id, root_author, ok)
        return JSONResponse({"status": "deleted-single" if ok else "denied",
                             "reason": "not-thread-author"})

    res = delete_teams_thread(service_url, conversation_id, team_group_id=team_id)
    return JSONResponse({"status": "thread-deleted", **res})


@router.post("/api/teams/messages")
async def teams_messages(request: Request):
    """Bot Framework messaging endpoint.

    Flow: 404 unless a bot app id is configured → verify the Bot Framework JWT
    (RS256 signature, iss, aud, exp; fail closed) → parse Activity → bind the
    token's serviceUrl claim → require an @mention of the bot → resolve the
    sender from aadObjectId + tenant via the directory (unmapped → dropped) →
    run brain through the sensitivity gate → post reply via the connector.
    Non-message / non-mention activities are acknowledged and ignored.
    """
    if not TEAMS_BOT_APP_ID:
        # Not configured → the endpoint does not exist (fail closed).
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    import asyncio

    ok, reason, claims = await asyncio.to_thread(
        authenticate_inbound_claims, request.headers.get("authorization"))
    if not ok:
        log.warning("teams: inbound auth rejected: %s", reason)
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    try:
        activity = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad json"}, status_code=400)
    if not isinstance(activity, dict):
        return JSONResponse({"error": "bad json"}, status_code=400)

    # The connector token names the serviceUrl it was minted for; an Activity
    # pointing our replies anywhere else is refused (Bot Framework guidance).
    _claim_url = str(claims.get("serviceurl") or claims.get("serviceUrl") or "")
    _svc = str(activity.get("serviceUrl") or "")
    if (_claim_url.rstrip("/") != _svc.rstrip("/") if _claim_url
            else _svc and not is_teams_service(_svc)):
        log.warning("teams: serviceUrl does not match the token claim — rejected")
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    # Reaction activities: a 🗑️ (trash) reaction added to one of ECHO'S posts
    # deletes it. NB: Teams only delivers reaction events to a bot for messages
    # the BOT sent — it is NOT notified of reactions on users' own messages — so
    # this necessarily scopes to Neo's own posts (which is also the only thing a
    # bot can delete via the connector).
    if activity.get("type") == "messageReaction":
        return _handle_reaction(activity, request.app.state.store)

    # Only handle message activities (ignore typing/conversationUpdate/etc).
    if activity.get("type") != "message":
        return JSONResponse({"status": "ignored", "reason": "non-message"})

    # Mention rule mirrors Slack's *channel* behavior, NOT its DM behavior:
    #   * 1:1 personal chat → respond to EVERY message (there is no @mention in
    #     a direct chat, just like a Slack DM). Requiring a mention here meant
    #     the bot ignored all DMs — the original "no reply" bug.
    #   * channel / groupChat → respond ONLY when @mentioned (tag-only).
    conv_type = (activity.get("conversation") or {}).get("conversationType", "")
    is_personal = conv_type == "personal"
    bot_id = activity.get("recipient", {}).get("id") or TEAMS_BOT_APP_ID
    mentioned = is_bot_mentioned(activity, TEAMS_BOT_APP_ID or bot_id)
    log.info(
        "teams: inbound type=message conv_type=%s mentioned=%s sender_present=%s",
        conv_type or "?", mentioned, bool((activity.get("from") or {}).get("id")),
    )
    if not is_personal and not mentioned:
        log.info("teams: channel message without bot @mention — ignoring")
        return JSONResponse({"status": "ignored", "reason": "not-mentioned"})

    text = strip_mentions(activity)
    if not text:
        return JSONResponse({"status": "ignored", "reason": "empty-after-strip"})

    service_url = activity.get("serviceUrl", "")
    conversation_id = (activity.get("conversation") or {}).get("id", "")
    reply_to_id = activity.get("id")
    # Channel threading: reply UNDER the originating post, never spawn a NEW
    # top-level thread in a shared channel. A reply within an existing thread
    # already carries the thread root (";messageid="); a top-level POST mention
    # does not, so anchor our reply (placeholder + answer) to the post's own id.
    if (
        (conv_type or "").lower() == "channel"
        and conversation_id
        and "messageid=" not in conversation_id
        and reply_to_id
    ):
        conversation_id = f"{conversation_id};messageid={reply_to_id}"
    # WHO is asking comes from the directory, never from the body.
    sender, _why = await asyncio.to_thread(resolve_sender, activity)
    if not sender:
        log.warning("teams: dropping message — sender not mapped (%s)", _why)
        return JSONResponse({"status": "ignored", "reason": "unmapped-sender"})
    # Human-readable channel label for the settings list (best-effort).
    _cd = activity.get("channelData") or {}
    channel_name = (
        (_cd.get("channel") or {}).get("name")
        or (_cd.get("team") or {}).get("name")
        or (activity.get("conversation") or {}).get("name")
        or (f"{conv_type} chat" if conv_type else None)
    )
    # The channel's parent team (M365 group) — needed to add a member to the
    # channel later. aadGroupId is the group id; id is the Teams team id (they
    # match for the /teams member API). Only present for channel messages.
    _team = _cd.get("team") or {}
    team_group_id = _team.get("aadGroupId") or _team.get("id")

    mods = _brain_modules()
    store = request.app.state.store

    def _process() -> None:
        """Typing indicator → brain (+ gate) → post reply. Blocking; runs off
        the event loop in production so concurrent messages don't collide."""
        import threading

        # Progress status while the brain runs (10–30s):
        #  * 1:1 / group chats: the typing indicator renders, so heartbeat it
        #    (Teams expires it after a few seconds).
        #  * CHANNELS: Teams does NOT render typing indicators in a team channel,
        #    so post a visible "working on it…" placeholder message and EDIT it
        #    into the final answer — otherwise the channel looks dead mid-run.
        is_channel = (conv_type or "").lower() == "channel"
        placeholder_id: Optional[str] = None
        stop = threading.Event()

        if is_channel:
            placeholder_id = post_activity(
                service_url, conversation_id,
                "🔄 On it — working on this…", reply_to_id=reply_to_id,
            )

        def _typing_heartbeat() -> None:
            send_typing(service_url, conversation_id)
            while not stop.wait(4):
                send_typing(service_url, conversation_id)

        beat = None
        if not is_channel:
            beat = threading.Thread(target=_typing_heartbeat, daemon=True)
            beat.start()
        try:
            reply = _run_brain_and_gate(
                mods=mods,
                text=text,
                conversation_id=conversation_id,
                sender=sender,
                store=store,
                conv_type=conv_type,
                service_url=service_url,
                reply_to_id=reply_to_id,
                channel_name=channel_name,
                team_group_id=team_group_id,
            )
        except Exception:  # noqa: BLE001
            log.exception("teams: brain pipeline crashed")
            reply = "Something went wrong on my end — try again in a moment."
        finally:
            stop.set()
        if reply and service_url and conversation_id:
            # Roster (channels only) so @Name in the reply becomes a real ping.
            members = (
                conversation_members(service_url, conversation_id)
                if is_channel else None
            )
            # In a channel, edit the placeholder in place; else post fresh.
            posted = False
            if placeholder_id:
                posted = update_activity(
                    service_url, conversation_id, placeholder_id, reply,
                    members=members,
                )
            if not posted:
                if not post_reply(
                    service_url, conversation_id, reply,
                    reply_to_id=reply_to_id, members=members,
                ):
                    log.warning("teams: reply not posted (connector unauthenticated?)")

    if _RUN_BRAIN_INLINE:
        # Tests: process synchronously so the stubbed post_reply is observed.
        _process()
        return JSONResponse({"status": "ok"})

    # Production: ACK the Bot Framework instantly (so it doesn't retry/duplicate
    # the activity on a slow reply) and run the brain off the event loop so a
    # rapid second message doesn't collide with an in-flight run.
    asyncio.get_event_loop().run_in_executor(None, _process)
    return JSONResponse({"status": "accepted"})


def register_router(app) -> None:
    """Include the Teams router on the FastAPI app (callable form matching the
    approvals/pwa/integrations/chat house style).

    Called unconditionally from ``neo/web/app.py:create_app``. The route
    itself answers 404 until TEAMS_BOT_APP_ID is set, and then accepts only
    Bot-Framework-signed requests. Point the Azure Bot messaging endpoint at
    <public_base_url>/api/teams/messages
    """
    app.include_router(router)
