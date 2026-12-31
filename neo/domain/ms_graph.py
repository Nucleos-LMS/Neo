"""Microsoft Graph delegated-access client for Neo.

Brings Neo's Microsoft 365 surface (SharePoint, OneDrive, Mail, Teams) to
parity with the Google side. The trigger task: "mirror a Drive folder into
SharePoint, share with the same people" — see bugs/ms-graph-integration.md.

Architecture mirrors neo/domain/readai_search.py:
  - Token loaded from <creds_dir>/ms_graph_token.json
    (written by neo/web/routes/auth.py after a Microsoft OAuth callback that
    granted the full Graph delegated scope set).
  - Auto-refresh on 401 OR within EXPIRY_SKEW_SECS of stamped expiry.
  - Refresh hits Microsoft's v2.0 token endpoint:
      POST https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token
  - Atomic token persist (tempfile + os.replace) + chmod 0640 + setfacl
    for the turn account so concurrent refreshers + other writers don't
    corrupt the file or strip the read ACL.
  - All Graph calls go through one _http_request seam tests monkeypatch.

Permissions are DELEGATED (acting as Avery), never application-only. That's
intentional: Avery's actual share-link visibility is what users see; an
app-only token would let Neo reach things Avery can't.

Public API (see method docstrings):
  list_sites()                                  enumerate tenant sites
  get_drive_root(site_id)                       drive ID for a site
  list_folder(drive_id, item_id)                children of an item
  create_folder(drive_id, parent_id, name)      mkdir
  upload_file(drive_id, parent_id, name, ...)   <4MB upload (single-shot PUT)
  upload_large_file(drive_id, parent_id, name,  any-size upload via resumable
                     content=/stream=, size=)    createUploadSession + chunked
                                                 PUTs with 5xx retry
  add_permission(drive_id, item_id, emails,     invite users / share file
                  role, send_invitation)
  resolve_user(email)                           AAD user dict or None
  mirror_drive_folder_to_sharepoint(...)        dry-run plan / execute

  Outlook mail (replaces Superhuman on the work-account critical path):
    search_mail(query, *, top)                  full-text /me/messages search
    list_mail(folder, *, top)                   recent messages in a folder
    get_mail(message_id)                        single message
    list_drafts(*, top)                         existing drafts (for the
                                                 'UPDATE, NEVER DUPLICATE' rule)
    create_draft(to, subject, body, ...)        POST /me/messages (status=draft)
    update_draft(message_id, ...)               PATCH /me/messages/{id}
    send_draft(message_id)                      POST /me/messages/{id}/send

  Outlook calendar (replaces Google Calendar on the work-account critical path):
    list_calendar_events(start, end, ...)       /me/calendarView (recurrences
                                                 expanded across the window)
    get_event(event_id)                         single event
    create_event(subject, start, end, ...)      POST /me/events
    update_event(event_id, ...)                 PATCH /me/events/{id}
    delete_event(event_id)                      DELETE /me/events/{id}
    find_meeting_times(attendees, ...)          POST /me/findMeetingTimes

The mirror function defaults to dry_run=True per Avery's "don't auto-act on
shared-state changes" feedback. A dry-run round-trip only does GETs (to
resolve_user each share recipient); no folder is created, no file is
uploaded, no permission grant fires until the caller passes dry_run=False.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import string
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from neo.domain import provider_breaker as _breaker
from pathlib import Path
from neo.core.paths import creds_dir as _paths_creds_dir  # NEO_CREDS_DIR > NEO_DATA > config
from neo.core.paths import creds_dir_at_import as _creds_dir_at_import  # import-time: logs, never raises
from typing import IO, Any, Callable
from neo.core.config import env_get

log = logging.getLogger("neo.domain.ms_graph")
# Graph addresses a drive's top folder as the item "root" (a URL segment).
_DRIVE_ROOT = "root"

from neo.core.env_guard import assert_can_send
from neo.domain import turn_http


#: Graph paths that TRANSMIT to a human or DESTROY something. Everything else
#: -- including the POST that creates a draft and the PATCH that edits one --
#: is reversible and stays open, so the guard never blocks the drafting half
#: of the product.
#:
#: This list was WRONG when first written: it covered only the obvious mail
#: verbs, so an AST audit of all 27 non-GET call sites found four
#: shapes that reach a real person and were sailing straight through --
#: ``/invitations`` mails an external guest, ``/invite`` shares a file AND
#: mails the recipients, and ``/me/events`` create/update MAILS EVERY ATTENDEE.
#: A deny list rots exactly like the method list it replaced, so
#: ``test_send_guard_coverage`` now re-walks the AST and fails on any non-GET
#: path that is in neither this list nor the reviewed-open set.
_IRREVERSIBLE_PATH_RE = re.compile(
    r"("
    r"/sendMail$|/send$|/forward$|/reply$|/replyAll$"   # mail: transmits
    r"|/invitations$"                                   # guest invite: emails
    r"|/invite$"                                        # drive share: emails
    r"|/events$|/events/[^/]+$"                         # calendar: mails attendees
    r"|/users$|/users/[^/]+$"                           # real AAD accounts
    r")",
    re.IGNORECASE,
)


def _is_irreversible(method: str, path: str) -> bool:
    """True when this Graph round-trip transmits to a human or destroys data.

    Method-aware on purpose. The path patterns alone are NOT safe to apply
    blind: ``/me/events`` is also how the calendar is READ, so matching on
    path without excluding GET would block ``list_calendar_events`` and take
    scheduling down with it.
    """
    verb = (method or "").upper()
    if verb in ("GET", "HEAD"):
        return False
    if verb == "DELETE":
        return True
    return bool(_IRREVERSIBLE_PATH_RE.search((path or "").split("?")[0].rstrip("/")))


# Paths match the neo/web/routes/auth.py persistence target. Override via
# constructor args in tests; never via env in production code.
DEFAULT_TOKEN_PATH = _creds_dir_at_import() / "ms_graph_token.json"
DEFAULT_FLAG_PATH = _creds_dir_at_import() / "ms_graph_enabled.flag"

GRAPH_BASE = "https://graph.microsoft.com/v1.0"

# Second (admin) MS Graph identity — the org's privileged admin account's
# delegated token (org setting ``m365_admin_user``), which
# carries the directory-admin roles needed for user/license provisioning.
# Connected via the web app's Microsoft login (routed to this slot by email). Used
# ONLY for privileged ops (create_user, subscribedSkus, assignLicense);
# everyday Graph work stays on the default identity.
ADMIN_TOKEN_PATH = _creds_dir_at_import() / "ms_graph_admin_token.json"
ADMIN_FLAG_PATH = _creds_dir_at_import() / "ms_graph_admin_enabled.flag"
TOKEN_ENDPOINT_TEMPLATE = (
    "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
)

# Refresh this many seconds before the stamped expiry so a call never races
# a 1-hour lifetime to a mid-flight 401. Microsoft access tokens default to
# 3600s; 60s gives plenty of headroom on slow networks.
EXPIRY_SKEW_SECS = 60

from neo.core.vault_acl import TURN_ACCOUNT as ACL_READ_USER  # once the legacy turn account, now deleted

# 4MB is the hard ceiling for single-shot PUT uploads on the Graph
# /content endpoint. Above that the resumable createUploadSession path
# (see upload_large_file) takes over.
UPLOAD_SINGLE_SHOT_MAX = 4 * 1024 * 1024
#: From a turn: what the service takes and holds for one question.
TURN_UPLOAD_MAX = 25_000_000

# Graph resumable upload requires every non-final chunk be a multiple
# of 320 KiB. The default 10 MiB chunk (32× boundary) balances PUT
# overhead against memory + retry cost. Hard ceiling per Graph is
# 60 MiB; going larger gets a 416.
UPLOAD_CHUNK_BOUNDARY = 320 * 1024
UPLOAD_CHUNK_SIZE_DEFAULT = 10 * 1024 * 1024
UPLOAD_CHUNK_SIZE_MAX = 60 * 1024 * 1024

# Per-chunk PUT retry policy. Graph throttles return 429 + Retry-After;
# 5xx are transient. 5 attempts with exponential backoff (2,4,8,16,32s)
# clears the vast majority of network blips without burning the upload
# session lifetime (which is hours).
UPLOAD_MAX_RETRIES = 5
UPLOAD_RETRY_BASE_DELAY = 2.0
UPLOAD_RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})


class GraphCredentialError(RuntimeError):
    """Raised when the token file is missing or unrecoverably broken."""


class GraphDisabled(RuntimeError):
    """Raised when ms_graph_enabled.flag is missing — same gate pattern as
    clickup_enabled.flag / readai_enabled.flag."""


class GraphAPIError(RuntimeError):
    """Raised for non-2xx, non-recoverable Graph API responses."""


class GraphDegraded(GraphAPIError, _breaker.ProviderDegraded):
    """Poll-mode call skipped (or failed) because Microsoft Graph is
    degraded. A GraphAPIError, so every existing ``except`` keeps working,
    and a ProviderDegraded, so routes can answer 200 + ``degraded``."""

    def __init__(self, provider: str, scope: str, reason: str):
        GraphAPIError.__init__(self, f"{provider} degraded ({scope}): {reason}")
        self.provider = provider
        self.scope = scope
        self.reason = reason



# Detects a body that is ALREADY HTML (real tags), so we don't double-escape a
# caller that pre-converted (e.g. draft_send's send-time _text_to_html).
_HTML_TAG_RE = None


def _looks_like_html(s: str) -> bool:
    """True if the string already carries HTML structure (a break/paragraph/
    anchor/div/span tag). Used to skip plain->HTML conversion for bodies a
    caller already rendered to HTML."""
    import re
    global _HTML_TAG_RE
    if _HTML_TAG_RE is None:
        _HTML_TAG_RE = re.compile(
            r"(?i)<\s*(br|/?\s*p|/?\s*div|/?\s*span|a\b|/?\s*html|/?\s*body)"
        )
    return bool(_HTML_TAG_RE.search(s or ""))


def plain_to_html(text: str) -> str:
    """Convert a PLAIN-TEXT (optionally markdown-link) body to HTML for a Graph
    mail draft.

    Graph stores draft/mail bodies as ``contentType: HTML`` by default. Raw
    ``\\n`` newlines put into an HTML body are INSIGNIFICANT whitespace: Graph
    normalizes them away, so a plain-text body with paragraph breaks collapses
    into one run-on line in both the Outlook draft and the delivered mail (and,
    via the card's live-sync poll, in the Neo draft card too). The fix is to
    turn newlines into real ``<br>`` breaks up front. Mirrors draft_send's
    send-time ``_text_to_html`` so a draft looks the same before and after send:
    escape first (safe), turn markdown ``[label](url)`` and bare URLs into real
    anchors, then ``\\n`` -> ``<br>`` (so a blank line becomes ``<br><br>`` and
    renders as the paragraph gap Avery expects)."""
    import html as _html
    import re

    escaped = _html.escape(text or "")

    def _repl(m: "re.Match") -> str:
        if m.group(1) is not None:  # markdown [label](url)
            return f'<a href="{m.group(2)}">{m.group(1)}</a>'
        u = m.group(3)  # bare url — trim trailing punctuation / unbalanced ')'
        tail = ""
        while u and (u[-1] in ".,;:!?" or (u[-1] == ")" and u.count("(") < u.count(")"))):
            tail = u[-1] + tail
            u = u[:-1]
        return f'<a href="{u}">{u}</a>{tail}'

    # The markdown URL alternation tolerates BALANCED parens inside the URL
    # (SharePoint folder paths like ".../Folder (draft)/..." carry them
    # literally) — a plain [^)\s]+ stopped at the first ')' and truncated the
    # href, leaving ')' garbage in the text.
    linked = re.sub(
        # mailto: only with a well-formed address (Outlook @mentions are
        # mailto anchors; they mirror to [@Name](mailto:...) and were sent
        # back as literal markdown). Never javascript: etc.
        r"\[([^\]\n]+)\]\((https?://[^()\s]*(?:\([^()\s]*\)[^()\s]*)*"
        r"|mailto:[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,})\)"
        r"|(https?://[^\s<]+)",
        _repl,
        escaped,
    )
    return linked.replace("\n", "<br>")


def _prep_body(content: str, body_type: str, body_is_html: bool) -> str:
    """Prepare a body string for a Graph write. For HTML bodies, convert a
    plain-text body to HTML (newlines -> <br>) unless the caller says it's
    already HTML or it visibly contains tags. Text bodies pass through."""
    if content is None:
        return content
    if (body_type or "").upper() != "HTML":
        return content
    if body_is_html or _looks_like_html(content):
        return content
    return plain_to_html(content)


# PidLidAppointmentNotAllowForward — the MAPI property behind Outlook's
# "Allow forwarding" checkbox. Boolean, and NEGATIVE: false means guests
# MAY forward the invite and bring other people.
NOT_ALLOW_FORWARD_PROP = (
    "Boolean {00062002-0000-0000-c000-000000000046} Id 0x825A"
)


def actual_sender(msg: dict | None) -> dict[str, str]:
    """``{"name", "address", "on_behalf_of"}`` for the person who actually SENT
    a Graph message.

    Graph's ``from`` is the mailbox the message is written as; ``sender`` is the
    one that transmitted it. They differ when someone forwards a meeting invite
    (Outlook keeps the ORGANIZER in ``from``) and for send-on-behalf / delegate
    mail. Every email card read ``from``, so a forwarded invite rendered as if its
    organizer had sent it, and a reply to it went to that original sender
    instead of the colleague who forwarded it. When the two differ, the transmitter is the
    sender and the ``from`` principal is kept as ``on_behalf_of``, which is
    how Outlook itself labels it ("Alex on behalf of Jordan").
    """
    m = msg or {}
    frm = (m.get("from") or {}).get("emailAddress") or {}
    snd = (m.get("sender") or {}).get("emailAddress") or {}
    f_addr = (frm.get("address") or "").strip()
    s_addr = (snd.get("address") or "").strip()
    # An Exchange legacy DN ("/O=EXCHANGELABS/...") is not an address; never
    # let one displace a real SMTP address.
    if s_addr and "@" in s_addr and s_addr.lower() != f_addr.lower():
        return {
            "name": (snd.get("name") or "").strip() or s_addr,
            "address": s_addr,
            "on_behalf_of": (frm.get("name") or "").strip() or f_addr,
        }
    return {
        "name": (frm.get("name") or "").strip() or f_addr,
        "address": f_addr,
        "on_behalf_of": "",
    }


_REFRESH_LOCKS: dict[str, "threading.Lock"] = {}
_REFRESH_LOCKS_GUARD = threading.Lock()


def _refresh_lock_for(token_path) -> "threading.Lock":
    """One lock per token file, process-wide."""
    key = str(token_path)
    with _REFRESH_LOCKS_GUARD:
        lk = _REFRESH_LOCKS.get(key)
        if lk is None:
            lk = _REFRESH_LOCKS[key] = threading.Lock()
        return lk


class GraphClient:
    """Delegated-access Microsoft Graph client.

    Construct without arguments in production — defaults resolve the
    credentials dir. Tests pass explicit paths + a fake _http_request to
    avoid network and filesystem coupling.
    """

    _token: dict[str, Any] | None = None

    def __init__(
        self,
        *,
        token_path: Path | str = DEFAULT_TOKEN_PATH,
        flag_path: Path | str = DEFAULT_FLAG_PATH,
        graph_base: str = GRAPH_BASE,
        require_flag: bool = True,
        now_fn: Callable[[], float] = time.time,
    ):
        self.token_path = Path(token_path)
        self.flag_path = Path(flag_path)
        self.graph_base = graph_base.rstrip("/")
        self.require_flag = require_flag
        self._now = now_fn
        self._token = None
        # Per-call socket timeout. 60 s is the historical default; a poller
        # that runs every few seconds (the draft-status card) sets this low,
        # because during a Graph outage (502/503/504 after 3-30 s
        # each) a 60 s wait per call is what filled every browser connection.
        self.timeout: float = 60.0
        # Poll mode (see neo.domain.provider_breaker): set by for_polling().
        self.poll_provider: str | None = None
        self.poll_scope: str = "*"

    PROVIDER = "microsoft"
    # Class-level defaults as well as the __init__ assignments: tests (and
    # the odd caller) build a client with __new__ and never run __init__.
    timeout: float = 60.0
    poll_provider: str | None = None
    poll_scope: str = "*"
    #: In a turn: whose key the service is to use ("" = by the token path),
    #: and for whom the caller asked. See ``neo/domain/turn_http.py``.
    turn_as: str = ""
    turn_person: str = ""

    def held_as(self) -> tuple[str, str]:
        if self.turn_as:
            return self.turn_as, ""
        return turn_http.hint(self.token_path, DEFAULT_TOKEN_PATH, ADMIN_TOKEN_PATH)

    def for_polling(self, scope: str | None = "*") -> "GraphClient":
        """Put THIS client into poll mode for a UI poller: short per-call
        timeout, and the shared breaker for (microsoft, scope). An open
        breaker means no network call at all, just GraphDegraded. Returns
        self so it chains at the call site."""
        self.timeout = _breaker.POLL_TIMEOUT
        self.poll_provider = self.PROVIDER
        self.poll_scope = (str(scope or "").strip().lower() or "*")
        return self

    def _poll_guard(self) -> None:
        if self.poll_provider:
            _breaker.check(self.poll_provider, self.poll_scope, GraphDegraded)

    def _poll_failed(self, reason: BaseException | str) -> GraphDegraded:
        _breaker.trip(self.poll_provider or self.PROVIDER, self.poll_scope, reason)
        return GraphDegraded(self.poll_provider or self.PROVIDER, self.poll_scope, str(reason)[:300])

    # ---- token plumbing -------------------------------------------------

    def _load_token(self) -> dict[str, Any]:
        if self._token is None and turn_http.in_turn():
            return {"access_token": "held-by-service", "expires_at": 2 ** 40}
        if self._token is None:
            if self.require_flag and not self.flag_path.exists():
                raise GraphDisabled(
                    f"ms_graph_enabled.flag missing at {self.flag_path} — "
                    "MS Graph access is not authorized. Sign in at "
                    "/auth/microsoft/login (the web app) to mint the token."
                )
            if not self.token_path.exists():
                raise GraphCredentialError(
                    f"MS Graph token missing at {self.token_path}. Run the "
                    "OAuth flow at /auth/microsoft/login first."
                )
            try:
                self._token = json.loads(self.token_path.read_text())
            except (OSError, json.JSONDecodeError) as e:
                raise GraphCredentialError(
                    f"MS Graph token at {self.token_path} unreadable: {e}"
                ) from e
        return self._token

    def _preserve_perms(self, path: Path) -> None:
        """Re-assert owner-only perms + the turn account's read ACL after a write."""
        try:
            os.chmod(path, 0o640)
        except OSError:
            log.warning("ms_graph: chmod failed on %s", path, exc_info=True)
        if shutil.which("setfacl"):
            try:
                subprocess.run(
                    ["setfacl", "-m", f"u:{ACL_READ_USER}:r", str(path)],
                    check=False, capture_output=True, timeout=10,
                )
            except (OSError, subprocess.SubprocessError):
                log.warning(
                    "ms_graph: setfacl failed on %s", path, exc_info=True
                )

    def _save_token(self, token: dict[str, Any]) -> None:
        """Persist atomically. Matches readai_search._save_token's contract:
        tempfile + fsync + os.replace, then chmod+ACL. Concurrent readers
        never see a half-written JSON file."""
        self._token = token
        target = self.token_path
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=str(target.parent), prefix=".ms_graph_token.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(token, fh, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        self._preserve_perms(target)

    def _refresh_token(self) -> dict[str, Any]:
        """Single-flight wrapper: concurrent callers on the same token file
        refresh ONCE. Microsoft rotates refresh tokens, so two parallel grants
        race (the loser can be rejected or overwrite the winner's token)."""
        if self._token is None and turn_http.in_turn():
            return self._load_token()       # the service refreshes
        try:
            before = (self._load_token() or {}).get("access_token")
        except Exception:  # noqa: BLE001 - let the real refresh raise it
            before = None
        with _refresh_lock_for(getattr(self, "token_path", None) or id(self)):
            if before:
                # Re-read the FILE, not self._token: the thread that won the
                # lock is usually a DIFFERENT GraphClient on the same token
                # file, so our in-memory copy is still the stale one.
                cur = self._reread_token_file()
                if (cur and cur.get("access_token") and cur["access_token"] != before
                        and int(cur.get("expires_at", 0)) - int(self._now()) > EXPIRY_SKEW_SECS):
                    self._token = cur
                    return cur  # another thread already refreshed while we waited
            return self._refresh_token_unlocked()

    def _reread_token_file(self) -> dict[str, Any] | None:
        """The token as it is on disk now, or None if unreadable."""
        try:
            return json.loads(self.token_path.read_text())
        except (OSError, ValueError, AttributeError):
            return None

    def _refresh_token_unlocked(self) -> dict[str, Any]:
        """refresh_token grant against Microsoft's v2.0 token endpoint.

        Persists the rotated token. Microsoft DOES rotate refresh tokens on
        each grant; treating the response's refresh_token as authoritative
        is required for the refresh to keep working past the first cycle.
        """
        token = self._load_token()
        refresh_token = token.get("refresh_token")
        if not refresh_token:
            raise GraphCredentialError(
                "MS Graph token has no refresh_token — manual reauth "
                "required at /auth/microsoft/login (offline_access scope "
                "must be granted)."
            )
        # The org's sign-in app (settings, then MICROSOFT_* env) when the
        # token does not name its issuer (conn_providers).
        from neo.core import conn_providers as _cp
        _org = _cp.signin_app("microsoft")
        tenant = token.get("tenant_id") or _org.tenant or "common"
        client_id = token.get("client_id") or _org.client_id
        # client_secret resolution order (verified — env-only path
        # was the cause of AADSTS7000218 failures in neo-slack.service, whose
        # env file doesn't carry MICROSOFT_CLIENT_SECRET):
        #   1. MICROSOFT_CLIENT_SECRET env var (web app path)
        #   2. m365_oauth_client.json's client_secret field (Slack channel path —
        #      this file is the canonical OAuth client config on the VPS and
        #      is already readable by the turn account)
        # Vault first (app_secrets "microsoft_app"), then rotated file, env,
        # m365_oauth_client.json: the ONE resolver sign-in also uses. The
        # file-only rotated_secret() skipped the vault, so a vault-card rotation
        # kept sending the expired secret on every Graph refresh
        # (AADSTS7000222).
        from neo.core.ms_app_secret import client_secret as _ms_secret
        client_secret = _ms_secret()
        if not client_secret:
            try:
                m365_path = os.environ.get(
                    "M365_OAUTH_CLIENT_PATH",
                    str(_paths_creds_dir() / "m365_oauth_client.json"),
                )
                with open(m365_path) as fh:
                    m365 = json.load(fh)
                client_secret = m365.get("client_secret", "") or ""
                if client_secret and not client_id:
                    client_id = m365.get("client_id", "")
            except (OSError, json.JSONDecodeError):
                pass
        endpoint = TOKEN_ENDPOINT_TEMPLATE.format(tenant=tenant)
        form: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        }
        if client_secret:
            # Confidential clients send the secret either as a Basic-auth
            # header or in the form body. Microsoft accepts both; the form
            # body is simpler and matches how the OAuth callback originally
            # exchanged the code.
            form["client_secret"] = client_secret
        status, body, _ = self._http_request(
            "POST",
            endpoint,
            data=urllib.parse.urlencode(form).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if status != 200:
            raise GraphCredentialError(
                f"MS Graph token refresh failed: HTTP {status}: {body[:300]}"
            )
        try:
            fresh = json.loads(body)
        except json.JSONDecodeError as e:
            raise GraphCredentialError(
                f"MS Graph token refresh returned non-JSON: {e}"
            ) from e
        now = int(self._now())
        persist = dict(token)
        persist["access_token"] = fresh["access_token"]
        if fresh.get("refresh_token"):
            persist["refresh_token"] = fresh["refresh_token"]
        persist["expires_at"] = now + int(fresh.get("expires_in", 3600))
        persist["issued_at"] = now
        if fresh.get("scope"):
            persist["scope"] = fresh["scope"]
        if fresh.get("token_type"):
            persist["token_type"] = fresh["token_type"]
        self._save_token(persist)
        log.info(
            "ms_graph: refreshed access token, expires_at=%d",
            persist["expires_at"],
        )
        return persist

    def _access_token(self) -> str:
        """Return a usable access token, refreshing preemptively if it's
        within EXPIRY_SKEW_SECS of expiry."""
        token = self._load_token()
        expires_at = int(token.get("expires_at", 0))
        if expires_at - int(self._now()) <= EXPIRY_SKEW_SECS:
            log.info(
                "ms_graph: token within %ds of expiry, refreshing",
                EXPIRY_SKEW_SECS,
            )
            token = self._refresh_token()
        return token["access_token"]

    # ---- HTTP seam (monkeypatched in tests) -----------------------------

    def _http_request(
        self,
        method: str,
        url: str,
        *,
        data: bytes | None = None,
        json_body: dict | None = None,
        headers: dict | None = None,
    ) -> tuple[int, str, bytes]:
        """Single HTTP seam used by both Graph calls and token refresh.

        Returns (status_code, body_text, body_bytes). 4xx/5xx come back as
        status codes rather than raising so callers can branch on 401/404.
        Tests monkeypatch this method to avoid network."""
        if turn_http.in_turn():
            return turn_http.graph(self, method, url, data=data, json_body=json_body, headers=headers)
        headers = dict(headers or {})
        if json_body is not None:
            data = json.dumps(json_body).encode()
            headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                return resp.getcode(), raw.decode(errors="replace"), raw
        except urllib.error.HTTPError as e:
            raw = e.read()
            return e.code, raw.decode(errors="replace"), raw

    def _graph_call(
        self,
        method: str,
        path: str,
        *,
        json_body: dict | None = None,
        data: bytes | None = None,
        content_type: str | None = None,
        expect_json: bool = True,
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        """One Graph API round-trip with a single 401-triggered refresh+retry.

        Returns the parsed JSON body, or raw text if expect_json=False, or
        None for 204 No Content.
        """
        # IRREVERSIBLE VERBS ARE GATED AT THE TRANSPORT, not on a
        # list of method names: a list rots the moment someone adds a wrapper,
        # and `triage._conversation_id_for` reached Graph through a bare
        # `_graph_call("POST", ...)` with the real delegated token from the
        # test suite -- swallowed by a bare `except Exception`, so it never
        # went red. Matching on the PATH (not just non-GET) is deliberate:
        # create_draft/update_draft are POST/PATCH and must keep working,
        # because drafting is the safe half of the product.
        if _is_irreversible(method, path):
            assert_can_send("ms_graph")
        if path.startswith("http"):
            url = path
        else:
            url = f"{self.graph_base}/{path.lstrip('/')}"

        def _do(token: str) -> tuple[int, str, bytes]:
            headers: dict[str, str] = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            }
            if content_type and data is not None:
                headers["Content-Type"] = content_type
            if extra_headers:
                headers.update(extra_headers)
            return self._http_request(
                method, url, data=data, json_body=json_body, headers=headers,
            )

        self._poll_guard()
        try:
            status, body, _raw = _do(self._access_token())
            if status == 401:
                log.info("ms_graph: %s %s 401, refreshing token and retrying",
                         method, path)
                fresh = self._refresh_token()
                status, body, _raw = _do(fresh["access_token"])
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            # Transport failure (timeout, DNS, reset). In poll mode that is
            # the breaker's business; otherwise exactly what it always was.
            if self.poll_provider:
                raise self._poll_failed(e) from e
            raise
        if self.poll_provider and _breaker.status_is_transport_failure(status):
            raise self._poll_failed(
                f"Graph {method} {path} failed: HTTP {status}: "
                + (body[:200] if body else "(no response body)"))

        # ERRORS ARE CHECKED FIRST. This used to read
        #     if status == 204 or not body: return None
        #     if status >= 400: raise ...
        # so ANY failure that came back with an empty body returned None
        # instead of raising — and Graph returns an empty body on plenty of
        # them (403 on a missing scope, 404 on a draft already consumed, most
        # 5xx). A failed send was therefore INDISTINGUISHABLE from a
        # successful one: /messages/{id}/send returns 202 + empty on success,
        # so the caller saw None either way, returned normally, and the card
        # marked itself sent and posted "✅ Sent to …".
        #
        # A thread then reported a send that had failed. The line ordering
        # here is what prevents that. The old order affected every call in this module, not just sends: draft updates, calendar
        # writes and deletes could all silently do nothing.
        if status >= 400:
            raise GraphAPIError(
                f"Graph {method} {path} failed: HTTP {status}: "
                + (body[:300] if body else "(no response body)")
            )
        if status == 204 or not body:
            return None
        if not expect_json:
            return body
        try:
            return json.loads(body)
        except json.JSONDecodeError as e:
            raise GraphAPIError(
                f"Graph {method} {path} returned non-JSON: {e}: {body[:200]}"
            ) from e

    # ---- public Graph wrappers ------------------------------------------

    def list_sites(self) -> list[dict[str, Any]]:
        """Enumerate the tenant's SharePoint sites.

        Uses /sites?search=* which returns all sites the signed-in user can
        see. Returns the `value` array; callers can match on `displayName`,
        `webUrl`, or `id` (the composite GUID Graph expects elsewhere).
        """
        resp = self._graph_call("GET", "/sites?search=*")
        return resp.get("value", []) if isinstance(resp, dict) else []

    def get_drive_root(self, site_id: str) -> dict[str, Any]:
        """Default document library (Drive) for a SharePoint site.

        Each site has a default Drive accessible via /sites/{id}/drive. The
        returned dict carries `id` (the drive_id used in all subsequent
        /drives/{drive_id}/... calls) and `webUrl`.
        """
        return self._graph_call(
            "GET", f"/sites/{site_id}/drive"
        ) or {}

    def list_folder(
        self, drive_id: str, item_id: str = "root",
    ) -> list[dict[str, Any]]:
        """Children of a folder. item_id='root' lists the drive's top level."""
        # Graph supports the special "root" placeholder for the drive root.
        path = (
            f"/drives/{drive_id}/{_DRIVE_ROOT}/children" if item_id == "root"
            else f"/drives/{drive_id}/items/{item_id}/children"
        )
        resp = self._graph_call("GET", path)
        return resp.get("value", []) if isinstance(resp, dict) else []

    def create_folder(
        self, drive_id: str, parent_id: str, name: str,
        *, conflict_behavior: str = "rename",
    ) -> dict[str, Any]:
        """Create a folder under parent_id. Returns the new folder's item dict.

        conflict_behavior="rename" matches the SharePoint UI's default for
        name collisions ("Folder (1)"). Override to "replace" or "fail"
        if a different policy is needed.
        """
        path = (
            f"/drives/{drive_id}/{_DRIVE_ROOT}/children" if parent_id == "root"
            else f"/drives/{drive_id}/items/{parent_id}/children"
        )
        body = {
            "name": name,
            "folder": {},
            "@microsoft.graph.conflictBehavior": conflict_behavior,
        }
        return self._graph_call("POST", path, json_body=body) or {}

    def upload_file(
        self, drive_id: str, parent_id: str, name: str, content: bytes,
    ) -> dict[str, Any]:
        """Single-shot upload of a small file (<4MB) into parent_id.

        Larger files: see upload_large_file (resumable createUploadSession).
        This method raises rather than auto-chunking so a 5MB Drive file
        can't silently ship as a corrupted 4MB SharePoint file when the
        caller forgot to switch paths.
        """
        if len(content) > UPLOAD_SINGLE_SHOT_MAX:
            raise GraphAPIError(
                f"upload_file: {name} is {len(content)} bytes, exceeds "
                f"single-shot ceiling {UPLOAD_SINGLE_SHOT_MAX}. Use "
                f"upload_large_file() instead."
            )
        # Graph quirks the path: name goes into the URL between a colon
        # pair and the :/content suffix. Encode the name so spaces /
        # unicode don't break the request line.
        encoded = urllib.parse.quote(name, safe="")
        if parent_id == "root":
            path = f"/drives/{drive_id}/{_DRIVE_ROOT}:/{encoded}:/content"
        else:
            path = f"/drives/{drive_id}/items/{parent_id}:/{encoded}:/content"
        return self._graph_call(
            "PUT", path, data=content, content_type="application/octet-stream",
        ) or {}

    def upload_large_file(
        self,
        drive_id: str,
        parent_id: str,
        name: str,
        *,
        content: bytes | None = None,
        stream: IO[bytes] | None = None,
        size: int | None = None,
        chunk_size: int = UPLOAD_CHUNK_SIZE_DEFAULT,
        conflict_behavior: str = "replace",
        progress_cb: Callable[[int, int], None] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> dict[str, Any]:
        """Upload a file of arbitrary size via Graph resumable upload session.

        Provide EITHER ``content`` (bytes already in memory) OR ``stream``
        (a readable binary stream) plus ``size`` (the exact byte length).
        Streams are consumed in ``chunk_size`` increments and never buffered
        whole, so the 50 GB Takeout zips can be piped through without OOMing.

        Steps:
          1. POST /createUploadSession against the target path → uploadUrl.
          2. PUT chunks to uploadUrl with Content-Range, NO Auth header
             (the URL is pre-signed). Retry retryable 5xx/429/408 with
             exponential backoff; non-retryable 4xx aborts.
          3. The final chunk's 200/201 response carries the DriveItem JSON,
             which is returned.

        conflict_behavior defaults to "replace" — for a one-shot migration
        you want idempotent re-runs to overwrite a partial prior upload
        rather than pile up "file (1).ext" duplicates. Override to "rename"
        or "fail" if you have a strict no-overwrite policy.
        """
        if content is not None and stream is not None:
            raise ValueError(
                "upload_large_file: pass content OR stream, not both"
            )
        if content is None and stream is None:
            raise ValueError(
                "upload_large_file: one of content/stream is required"
            )
        if content is not None:
            from io import BytesIO
            size = len(content)
            stream = BytesIO(content)
        if size is None:
            raise ValueError(
                "upload_large_file: size required when stream is provided "
                "(Graph needs the total length in the Content-Range header)"
            )
        if chunk_size <= 0 or chunk_size > UPLOAD_CHUNK_SIZE_MAX:
            raise ValueError(
                f"upload_large_file: chunk_size must be in (0, "
                f"{UPLOAD_CHUNK_SIZE_MAX}], got {chunk_size}"
            )
        if chunk_size % UPLOAD_CHUNK_BOUNDARY != 0:
            raise ValueError(
                f"upload_large_file: chunk_size {chunk_size} must be a "
                f"multiple of {UPLOAD_CHUNK_BOUNDARY} bytes (320 KiB) per "
                f"Graph's resumable-upload contract"
            )
        if conflict_behavior not in {"fail", "replace", "rename"}:
            raise ValueError(
                f"upload_large_file: conflict_behavior must be one of "
                f"fail/replace/rename, got {conflict_behavior!r}"
            )

        encoded = urllib.parse.quote(name, safe="")
        if turn_http.in_turn():
            # An upload session is a signed address anyone can write to, so a
            # turn does not get one. The service takes the file in one piece.
            if size > TURN_UPLOAD_MAX:
                raise GraphAPIError(
                    f"upload_large_file: {name} is {size} bytes; from a turn a file "
                    f"can be at most {TURN_UPLOAD_MAX} bytes")
            at = _DRIVE_ROOT if parent_id == "root" else f"items/{parent_id}"
            how = "" if conflict_behavior == "replace" else (
                f"?@microsoft.graph.conflictBehavior={conflict_behavior}")
            return self._graph_call(
                "PUT", f"/drives/{drive_id}/{at}:/{encoded}:/content{how}",
                data=stream.read(size), content_type="application/octet-stream") or {}
        if parent_id == "root":
            session_path = (
                f"/drives/{drive_id}/{_DRIVE_ROOT}:/{encoded}:/createUploadSession"
            )
        else:
            session_path = (
                f"/drives/{drive_id}/items/{parent_id}:/{encoded}"
                f":/createUploadSession"
            )
        session = self._graph_call(
            "POST",
            session_path,
            json_body={
                "item": {
                    "@microsoft.graph.conflictBehavior": conflict_behavior,
                    "name": name,
                },
            },
        ) or {}
        upload_url = session.get("uploadUrl")
        if not upload_url:
            raise GraphAPIError(
                f"upload_large_file: createUploadSession returned no "
                f"uploadUrl for {name}: {session}"
            )

        offset = 0
        last_item: dict[str, Any] = {}
        while offset < size:
            chunk = stream.read(chunk_size)
            if not chunk:
                # Stream exhausted before we hit `size`. That's a caller bug
                # (wrong size passed). Bail with a clear error rather than
                # leaving SharePoint with a truncated file.
                raise GraphAPIError(
                    f"upload_large_file: stream ended at byte {offset} but "
                    f"declared size={size} for {name}"
                )
            end = offset + len(chunk) - 1
            if end >= size:
                # Final chunk: trim if caller's stream over-read.
                if end + 1 > size:
                    chunk = chunk[: size - offset]
                    end = size - 1
            content_range = f"bytes {offset}-{end}/{size}"
            status = 0
            body = ""
            raw = b""
            for attempt in range(UPLOAD_MAX_RETRIES):
                status, body, raw = self._http_request(
                    "PUT",
                    upload_url,
                    data=chunk,
                    headers={
                        "Content-Range": content_range,
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(len(chunk)),
                    },
                )
                if status in (200, 201, 202):
                    break
                if status in UPLOAD_RETRYABLE_STATUSES:
                    delay = UPLOAD_RETRY_BASE_DELAY * (2 ** attempt)
                    log.warning(
                        "ms_graph: upload chunk %s of %s got HTTP %d, "
                        "retrying after %.1fs (attempt %d/%d)",
                        content_range, name, status, delay,
                        attempt + 1, UPLOAD_MAX_RETRIES,
                    )
                    sleep_fn(delay)
                    continue
                # Non-retryable. Abort the session so SharePoint doesn't
                # hold a half-uploaded shadow item.
                self._cancel_upload_session(upload_url)
                raise GraphAPIError(
                    f"upload_large_file: chunk {content_range} of {name} "
                    f"failed with HTTP {status}: {body[:300]}"
                )
            else:
                self._cancel_upload_session(upload_url)
                raise GraphAPIError(
                    f"upload_large_file: chunk {content_range} of {name} "
                    f"exhausted {UPLOAD_MAX_RETRIES} retries (last "
                    f"status {status}, body {body[:200]})"
                )

            offset = end + 1
            if progress_cb:
                try:
                    progress_cb(offset, size)
                except Exception:  # noqa: BLE001 — progress is best-effort
                    log.warning(
                        "ms_graph: progress_cb raised for %s", name,
                        exc_info=True,
                    )
            # 200/201 = final response carrying the DriveItem.
            # 202 = chunk accepted, more expected.
            if status in (200, 201):
                if body:
                    try:
                        last_item = json.loads(body)
                    except json.JSONDecodeError:
                        last_item = {}
                break

        return last_item

    def get_item(self, drive_id: str, item_id: str) -> dict[str, Any]:
        """Fetch a DriveItem's metadata (id, name, size, eTag, cTag,
        lastModifiedDateTime, webUrl, ...).

        The eTag/cTag are the optimistic-concurrency handles: capture one
        before an edit and pass it to update_file_content(if_match=...) so a
        concurrent online edit can't be silently clobbered on re-upload.
        """
        return self._graph_call(
            "GET", f"/drives/{drive_id}/items/{item_id}"
        ) or {}

    def get_item_by_path(self, drive_id: str, path: str) -> dict[str, Any]:
        """Resolve a DriveItem by its path under the drive root.

        ``path`` is slash-separated relative to the document library root
        (e.g. "Sales/Proposals/Foo/bar.docx"). Each segment is URL-encoded.
        """
        enc = "/".join(
            urllib.parse.quote(p, safe="") for p in path.strip("/").split("/")
        )
        return self._graph_call(
            "GET", f"/drives/{drive_id}/{_DRIVE_ROOT}:/{enc}"
        ) or {}

    def download_file(self, drive_id: str, item_id: str) -> bytes:
        """Return the raw bytes of a DriveItem's content.

        Graph's /content endpoint 302-redirects to a pre-signed download
        URL; urllib follows it. We go straight to _http_request (not
        _graph_call) because _graph_call decodes the body to text, which
        would corrupt binary Office files.
        """
        url = f"{self.graph_base}/drives/{drive_id}/items/{item_id}/content"

        def _do(token: str) -> tuple[int, str, bytes]:
            return self._http_request(
                "GET", url, headers={"Authorization": f"Bearer {token}"},
            )

        status, body, raw = _do(self._access_token())
        if status == 401:
            status, body, raw = _do(self._refresh_token()["access_token"])
        if status >= 400:
            raise GraphAPIError(
                f"download_file {item_id} failed: HTTP {status}: {body[:200]}"
            )
        return raw

    def update_file_content(
        self,
        drive_id: str,
        item_id: str,
        content: bytes,
        *,
        if_match: str | None = None,
    ) -> dict[str, Any]:
        """Replace an existing DriveItem's content in place (new version).

        Preserves the item id (and its share links / comment threads). When
        ``if_match`` is the eTag captured before the edit, Graph returns
        HTTP 412 (surfaced as GraphAPIError "HTTP 412") if the file changed
        in between — this is the atomic non-destructive guard: a concurrent
        online edit aborts the upload instead of being overwritten.
        """
        if len(content) > UPLOAD_SINGLE_SHOT_MAX:
            raise GraphAPIError(
                f"update_file_content: {item_id} content is {len(content)} "
                f"bytes, exceeds single-shot ceiling {UPLOAD_SINGLE_SHOT_MAX}."
            )
        extra = {"If-Match": if_match} if if_match else None
        return self._graph_call(
            "PUT",
            f"/drives/{drive_id}/items/{item_id}/content",
            data=content,
            content_type="application/octet-stream",
            extra_headers=extra,
        ) or {}

    def _cancel_upload_session(self, upload_url: str) -> None:
        """Best-effort DELETE on a failed upload session.

        Graph keeps the partial item visible in SharePoint as a shadow
        until the session is explicitly canceled OR expires (~hours).
        We don't propagate failures — the caller already has a bigger
        problem to surface than session-cleanup status.
        """
        try:
            self._http_request("DELETE", upload_url)
        except Exception:  # noqa: BLE001
            log.warning(
                "ms_graph: upload session cancel failed", exc_info=True,
            )

    def resolve_user(self, email: str) -> dict[str, Any] | None:
        """Resolve a tenant email to its AAD user object, or None.

        External emails (not in the tenant directory) return None — Graph
        responds with 404 for non-tenant identifiers, and we want callers
        (the mirror plan, in particular) to treat that as "guest invite
        needed" rather than a hard error.
        """
        if not email or "@" not in email:
            return None
        encoded = urllib.parse.quote(email, safe="@")
        try:
            return self._graph_call("GET", f"/users/{encoded}")
        except GraphAPIError as e:
            # 404 = user not in tenant. We can't easily distinguish 404
            # from other 4xx without leaking the API parser, so match on
            # the error message we constructed.
            msg = str(e)
            if "HTTP 404" in msg:
                return None
            raise

    def search_people(self, query: str, limit: int = 8) -> list[dict[str, Any]]:
        """Fuzzy people search for contact typeahead via ``/me/people?$search``
        (relevance-ranked colleagues/contacts). Returns ``[{name, email}]``.
        Best-effort: returns [] on ANY error — notably a 403 when the token
        lacks the People.Read scope — so the caller degrades gracefully rather
        than failing the whole federated lookup."""
        q = (query or "").strip()
        if len(q) < 2:
            return []
        params = urllib.parse.urlencode(
            {"$search": f'"{q}"', "$top": str(limit),
             "$select": "displayName,scoredEmailAddresses,userPrincipalName"},
            safe='$",:',
        )
        try:
            resp = self._graph_call("GET", f"/me/people?{params}")
        except Exception:  # noqa: BLE001 — missing scope (403) / transient → degrade
            return []
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for p in (resp or {}).get("value", []) or []:
            emails = p.get("scoredEmailAddresses") or []
            addr = ((emails[0].get("address") if emails else None)
                    or p.get("userPrincipalName") or "").strip().lower()
            if not addr or addr in seen:
                continue
            seen.add(addr)
            out.append({"name": p.get("displayName") or addr, "email": addr})
        return out

    # ---- personal contacts (Outlook Contacts folder) ---------------------

    def _mailbox_base(self, user: str | None) -> str:
        """/me for the token's own mailbox, /users/{upn-or-id} for another
        mailbox (requires an application-permission token, or delegated
        rights on that mailbox)."""
        return f"/users/{urllib.parse.quote(user)}" if user else "/me"

    def list_contacts(
        self, *, user: str | None = None, top: int = 100
    ) -> list[dict[str, Any]]:
        """Every saved contact in the mailbox's Contacts folder, paged to
        exhaustion. Needs Contacts.Read (delegated for /me, application for
        /users/{u})."""
        params = urllib.parse.urlencode(
            {"$top": str(top),
             "$select": "id,displayName,givenName,surname,emailAddresses,"
                        "businessPhones,homePhones,mobilePhone,companyName,"
                        "jobTitle,personalNotes,categories"},
            safe="$,",
        )
        path: str | None = f"{self._mailbox_base(user)}/contacts?{params}"
        out: list[dict[str, Any]] = []
        while path:
            resp = self._graph_call("GET", path) or {}
            out.extend(resp.get("value", []) or [])
            path = resp.get("@odata.nextLink")
        return out

    def create_contact(
        self, contact: dict[str, Any], *, user: str | None = None
    ) -> dict[str, Any]:
        """POST a contact into the mailbox's default Contacts folder.
        ``contact`` uses the Graph contact schema (givenName, surname,
        emailAddresses=[{address,name}], businessPhones, companyName, …).
        Needs Contacts.ReadWrite."""
        return self._graph_call(
            "POST", f"{self._mailbox_base(user)}/contacts", json_body=contact
        )

    def find_team_for_channel(self, channel_id: str) -> str | None:
        """Resolve the parent team (M365 group) id for a Teams *channel* id, by
        matching the channel across the teams Avery is in. Used to backfill the
        team id for threads created before we captured channelData.team — so the
        add-to-channel flow doesn't need a fresh message.

        Needs delegated ``Team.ReadBasic.All`` (joinedTeams) + ``Channel.Read
        Basic.All`` (list channels). Best-effort: returns None on any failure or
        no match. The channel id is compared on its base (``;messageid=`` and
        any conversation suffix stripped) since the connector's conversation_id
        is thread-anchored while Graph's channel id is not."""
        base = (channel_id or "").split(";")[0]
        if not base:
            return None
        try:
            teams = (self._graph_call("GET", "/me/joinedTeams") or {}).get("value", [])
        except Exception:  # noqa: BLE001
            return None
        for t in teams:
            tid = t.get("id")
            if not tid:
                continue
            try:
                chans = (self._graph_call(
                    "GET", f"/teams/{urllib.parse.quote(tid)}/channels"
                ) or {}).get("value", [])
            except Exception:  # noqa: BLE001
                continue
            for ch in chans:
                if (ch.get("id") or "").split(";")[0] == base:
                    return tid
        return None

    def list_team_members(self, team_id: str) -> list[dict[str, Any]]:
        """Members of a team via Graph — the AUTHORITATIVE, immediately-fresh
        list (the bot connector's conversation roster lags minutes+ behind an
        add, which made just-added people look 'not in channel'). Returns the
        raw member objects (displayName, userId, roles…). Best-effort []."""
        if not team_id:
            return []
        try:
            return (self._graph_call(
                "GET", f"/teams/{urllib.parse.quote(team_id)}/members"
            ) or {}).get("value", [])
        except Exception:  # noqa: BLE001
            return []

    def list_joined_channels(self) -> list[dict[str, str]]:
        """Flat ``[{team, team_id, channel, channel_id}]`` across Avery's
        joined teams — every channel a Teams post could target. Powers the
        draft card's channel picker. Same scopes as ``find_team_for_channel``.
        Best-effort: skips teams that error, returns [] on total failure."""
        out: list[dict[str, str]] = []
        try:
            teams = (self._graph_call("GET", "/me/joinedTeams") or {}).get("value", [])
        except Exception:  # noqa: BLE001
            return out
        for t in teams:
            tid = t.get("id")
            if not tid:
                continue
            try:
                chans = (self._graph_call(
                    "GET", f"/teams/{urllib.parse.quote(tid)}/channels"
                ) or {}).get("value", [])
            except Exception:  # noqa: BLE001
                continue
            for ch in chans:
                if ch.get("id"):
                    out.append({
                        "team": t.get("displayName") or "",
                        "team_id": tid,
                        "channel": ch.get("displayName") or "",
                        "channel_id": ch["id"],
                    })
        return out

    def find_channel_by_name(self, name: str) -> tuple[str, str] | None:
        """(team_id, channel_id) for a channel DISPLAY NAME across Avery's
        joined teams (exact match, case-insensitive). Web-born drafts only
        carry their target channel by name (meta['channel']) — this bridges
        name → postable ids so send/add-to-channel work without Neo having
        been @mentioned in the channel first. Same scopes as
        ``find_team_for_channel``. Best-effort: None on failure or no match."""
        want = (name or "").strip().lower()
        if not want:
            return None
        try:
            teams = (self._graph_call("GET", "/me/joinedTeams") or {}).get("value", [])
        except Exception:  # noqa: BLE001
            return None
        for t in teams:
            tid = t.get("id")
            if not tid:
                continue
            try:
                chans = (self._graph_call(
                    "GET", f"/teams/{urllib.parse.quote(tid)}/channels"
                ) or {}).get("value", [])
            except Exception:  # noqa: BLE001
                continue
            for ch in chans:
                if (ch.get("displayName") or "").strip().lower() == want and ch.get("id"):
                    return tid, ch["id"]
        return None

    def soft_delete_channel_message(
        self, team_id: str, channel_id: str, message_id: str,
    ) -> bool:
        """Soft-delete a channel message (Teams' own delete — recoverable by an
        admin). On behalf of the signed-in user, so it works for their own
        messages and, if they're a team owner, others' too. Returns True on 2xx.
        Raises GraphAPIError on 4xx/5xx so the caller can fall back."""
        if not (team_id and channel_id and message_id):
            return False
        path = (f"/teams/{urllib.parse.quote(team_id)}/channels/"
                f"{urllib.parse.quote(channel_id)}/messages/"
                f"{urllib.parse.quote(message_id)}/softDelete")
        self._graph_call("POST", path, expect_json=False)
        return True

    def channel_thread_message_ids(
        self, team_id: str, channel_id: str, root_id: str, *, cap: int = 200,
    ) -> list[dict[str, Any]]:
        """The root + all replies of a channel thread as
        ``[{id, author_id, is_bot}]`` (author_id = aadObjectId; is_bot True for an
        app/bot post). Used to delete a whole thread. Best-effort: returns at least
        the root on failure so the caller can still try."""
        def _entry(m: dict) -> dict[str, Any]:
            frm = m.get("from") or {}
            usr = frm.get("user") or {}
            app = frm.get("application") or {}
            return {"id": m.get("id"),
                    "author_id": usr.get("id") or app.get("id"),
                    "is_bot": bool(app)}
        out: list[dict[str, Any]] = []
        cbase = urllib.parse.quote(channel_id)
        tbase = urllib.parse.quote(team_id)
        try:
            root = self._graph_call(
                "GET", f"/teams/{tbase}/channels/{cbase}/messages/{urllib.parse.quote(root_id)}")
            if root:
                out.append(_entry(root))
        except Exception:  # noqa: BLE001
            out.append({"id": root_id, "author_id": None, "is_bot": False})
        try:
            url = (f"/teams/{tbase}/channels/{cbase}/messages/"
                   f"{urllib.parse.quote(root_id)}/replies?$top=50")
            while url and len(out) < cap:
                resp = self._graph_call("GET", url)
                for m in (resp or {}).get("value", []):
                    out.append(_entry(m))
                url = (resp or {}).get("@odata.nextLink")
        except Exception:  # noqa: BLE001
            pass
        return [e for e in out if e.get("id")]

    def find_user_by_mail(self, email: str) -> dict[str, Any] | None:
        """Find a directory user (incl. GUESTS) by their real mail address.

        ``resolve_user`` does an exact ``/users/{key}`` lookup which misses guests
        — their userPrincipalName is mangled (``name_domain#EXT#@tenant``) so the
        plain email 404s even though the guest exists. This filters on ``mail``
        instead. Returns the user object (id, displayName, userType) or None."""
        e = (email or "").strip()
        if not e or "@" not in e:
            return None
        flt = urllib.parse.quote(f"mail eq '{e}'")
        try:
            resp = self._graph_call(
                "GET",
                f"/users?$filter={flt}"
                "&$select=id,displayName,userType,mail,userPrincipalName",
            )
        except Exception:  # noqa: BLE001
            return None
        vals = (resp or {}).get("value") or []
        return vals[0] if vals else None

    def invite_guest(
        self, email: str, *, display_name: str | None = None,
        redirect_url: str = "https://teams.microsoft.com",
        send_message: bool = True,
    ) -> str | None:
        """Invite an external person as a guest into the tenant via ``POST
        /invitations``, returning the new guest's AAD object id (so they can then
        be added to a team). Used for people in a partner tenant who aren't in
        the directory yet. Needs delegated ``User.Invite.All`` — a 403 means the
        scope isn't consented. Raises GraphAPIError on failure."""
        if not email:
            raise GraphAPIError("invite_guest: email required")
        body: dict[str, Any] = {
            "invitedUserEmailAddress": email,
            "inviteRedirectUrl": redirect_url,
            "sendInvitationMessage": send_message,
        }
        if display_name:
            body["invitedUserDisplayName"] = display_name
        resp = self._graph_call("POST", "/invitations", json_body=body)
        return ((resp or {}).get("invitedUser") or {}).get("id")

    def add_team_member(
        self, team_id: str, user_id: str, *, as_owner: bool = False,
    ) -> dict[str, Any] | None:
        """Add a user to a team (= the roster of its standard channels) via
        ``POST /teams/{team-id}/members``. ``user_id`` is an AAD object id or
        UPN/email. ``as_owner`` grants the owner role; default is a plain member.

        Needs the delegated ``TeamMember.ReadWrite.All`` scope — a 403 here means
        the token hasn't been re-consented yet. Raises GraphAPIError on failure
        so the caller can surface a precise reason (already a member → 409/400,
        missing scope → 403) rather than a silent no-op.
        """
        if not (team_id and user_id):
            raise GraphAPIError("add_team_member: team_id and user_id required")
        bind_id = urllib.parse.quote(user_id, safe="@")
        body = {
            "@odata.type": "#microsoft.graph.aadUserConversationMember",
            "roles": ["owner"] if as_owner else [],
            "user@odata.bind":
                f"{self.graph_base}/users('{bind_id}')",
        }
        return self._graph_call(
            "POST", f"/teams/{urllib.parse.quote(team_id)}/members",
            json_body=body,
        )

    @staticmethod
    def _generate_temp_password(length: int = 16) -> str:
        """A strong temp password that satisfies AAD complexity rules.

        Guarantees at least one lower, upper, digit, and symbol so the
        Graph PATCH doesn't bounce on the tenant's password policy.
        """
        lowers, uppers, digits = string.ascii_lowercase, string.ascii_uppercase, string.digits
        symbols = "!@#$%^&*-_=+"
        pools = [lowers, uppers, digits, symbols]
        chars = [secrets.choice(p) for p in pools]
        all_chars = lowers + uppers + digits + symbols
        chars += [secrets.choice(all_chars) for _ in range(max(length, 12) - len(chars))]
        secrets.SystemRandom().shuffle(chars)
        return "".join(chars)

    def reset_password(
        self,
        user_id: str,
        *,
        new_password: str | None = None,
        force_change: bool = True,
    ) -> str:
        """Admin-reset a tenant user's password; returns the temp password.

        Synchronous PATCH /users/{id} with a passwordProfile. user_id may be
        the AAD object id or userPrincipalName/email. force_change=True makes
        the user rotate the temp on first sign-in (recommended). Needs the
        User.ReadWrite.All delegated scope.
        """
        pwd = new_password or self._generate_temp_password()
        ident = urllib.parse.quote(user_id, safe="@")
        self._graph_call(
            "PATCH",
            f"/users/{ident}",
            json_body={
                "passwordProfile": {
                    "password": pwd,
                    "forceChangePasswordNextSignIn": bool(force_change),
                }
            },
            expect_json=False,
        )
        log.info("ms_graph: reset password for user=%s force_change=%s", user_id, force_change)
        return pwd

    def create_user(
        self,
        *,
        display_name: str,
        user_principal_name: str,
        mail_nickname: str | None = None,
        password: str | None = None,
        force_change: bool = True,
        account_enabled: bool = True,
    ) -> dict[str, Any]:
        """Create a tenant user; returns the new user object (incl. id).

        The generated/temp password is added to the returned dict under
        ``_temp_password`` for the caller to deliver. Needs User.ReadWrite.All.
        """
        pwd = password or self._generate_temp_password()
        nickname = mail_nickname or user_principal_name.split("@", 1)[0]
        created = self._graph_call(
            "POST",
            "/users",
            json_body={
                "accountEnabled": bool(account_enabled),
                "displayName": display_name,
                "mailNickname": nickname,
                "userPrincipalName": user_principal_name,
                "passwordProfile": {
                    "password": pwd,
                    "forceChangePasswordNextSignIn": bool(force_change),
                },
            },
        )
        if isinstance(created, dict):
            created["_temp_password"] = pwd
        log.info("ms_graph: created user upn=%s", user_principal_name)
        return created

    def delete_user(self, user_id: str) -> None:
        """Delete a tenant user (30-day soft-delete recovery). User.ReadWrite.All."""
        ident = urllib.parse.quote(user_id, safe="@")
        self._graph_call("DELETE", f"/users/{ident}", expect_json=False)
        log.info("ms_graph: deleted user=%s", user_id)

    def set_account_enabled(self, user_id: str, enabled: bool) -> None:
        """Enable/disable sign-in for a user without deleting. User.ReadWrite.All."""
        ident = urllib.parse.quote(user_id, safe="@")
        self._graph_call(
            "PATCH", f"/users/{ident}",
            json_body={"accountEnabled": bool(enabled)}, expect_json=False,
        )
        log.info("ms_graph: set accountEnabled=%s for user=%s", enabled, user_id)

    def send_mail(self, *, to, subject: str, html: str, cc=None, reply_to=None,
                  bcc=None) -> None:
        """Send an email AS THE TOKEN OWNER (delegated Mail.Send) — i.e. from
        Avery's own mailbox, so the recipient sees it from him and it lands in
        his Sent. `to`/`cc`/`bcc`/`reply_to` are each one address or a list.

        `reply_to` sets the Reply-To header so a reply goes to that address
        (e.g. a website lead) rather than back to the sending mailbox."""
        addrs = to if isinstance(to, (list, tuple)) else [to]
        cc_addrs = cc if isinstance(cc, (list, tuple)) else ([cc] if cc else [])
        reply_addrs = reply_to if isinstance(reply_to, (list, tuple)) else ([reply_to] if reply_to else [])
        msg = {
            "subject": subject,
            "body": {"contentType": "HTML", "content": html},
            "toRecipients": [{"emailAddress": {"address": a}} for a in addrs if a],
        }
        if any(cc_addrs):
            msg["ccRecipients"] = [{"emailAddress": {"address": a}} for a in cc_addrs if a]
        bcc_addrs = bcc if isinstance(bcc, (list, tuple)) else ([bcc] if bcc else [])
        if any(bcc_addrs):
            msg["bccRecipients"] = [{"emailAddress": {"address": a}} for a in bcc_addrs if a]
        if any(reply_addrs):
            msg["replyTo"] = [{"emailAddress": {"address": a}} for a in reply_addrs if a]
        self._graph_call(
            "POST", "/me/sendMail",
            json_body={"message": msg, "saveToSentItems": True},
            expect_json=False,
        )
        log.info("ms_graph: sent mail to=%s cc=%s subject=%r", addrs, cc_addrs, subject)

    def send_teams_chat(self, user_id: str, text: str) -> None:
        """Send a 1:1 Teams chat message to a user (Chat.ReadWrite).

        Resolves/creates the oneOnOne chat between the token owner and the
        target user (Graph dedupes oneOnOne chats), then posts the message.
        """
        # Named guard, not just the transport one: this posts to
        # /chats/{id}/messages, which is indistinguishable by PATH from
        # creating a draft. The transport gate cannot see it -- which is why
        # the two layers are not redundant.
        assert_can_send("teams")
        me_id = (self._graph_call("GET", "/me") or {}).get("id")
        if not me_id:
            raise GraphAPIError("send_teams_chat: could not resolve /me id")
        # A oneOnOne chat with the token owner as both members is impossible:
        # Graph rejects two identical members ("Duplicate chat members") AND a
        # single member ("requires 2 members"). This happens when the approval
        # target IS the token owner. Surface a clear, catchable error so the
        # caller (approvals.send_teams) falls back to another channel — the
        # owner is always notified on Slack regardless.
        if user_id == me_id:
            raise GraphAPIError(
                "send_teams_chat: target user is the token owner; Teams has no "
                "self-chat via /chats. Use a different approval channel."
            )
        base = f"{self.graph_base}/users"
        chat = self._graph_call(
            "POST", "/chats",
            json_body={
                "chatType": "oneOnOne",
                "members": [
                    {
                        "@odata.type": "#microsoft.graph.aadUserConversationMember",
                        "roles": ["owner"],
                        "user@odata.bind": f"{base}('{me_id}')",
                    },
                    {
                        "@odata.type": "#microsoft.graph.aadUserConversationMember",
                        "roles": ["owner"],
                        "user@odata.bind": f"{base}('{user_id}')",
                    },
                ],
            },
        )
        chat_id = (chat or {}).get("id")
        if not chat_id:
            raise GraphAPIError("send_teams_chat: no chat id returned")
        self._graph_call(
            "POST", f"/chats/{chat_id}/messages",
            json_body={"body": {"contentType": "text", "content": text}},
        )
        log.info("ms_graph: sent teams chat to user=%s", user_id)

    def add_permission(
        self,
        drive_id: str,
        item_id: str,
        emails: list[str],
        *,
        role: str = "read",
        send_invitation: bool = True,
        message: str | None = None,
    ) -> dict[str, Any]:
        """Share a drive item with one or more recipients.

        role is "read" or "write" (matches the Graph /invite endpoint's
        `roles` array values). send_invitation=True asks Graph to email
        the recipients a notification + share link; external emails get
        auto-promoted to guest accounts in the tenant. We pass
        requireSignIn=true so the share isn't an anonymous link.
        """
        roles_value = ["write"] if role == "write" else ["read"]
        recipients = [{"email": e} for e in emails if e]
        body: dict[str, Any] = {
            "requireSignIn": True,
            "sendInvitation": bool(send_invitation),
            "roles": roles_value,
            "recipients": recipients,
        }
        if message:
            body["message"] = message
        return self._graph_call(
            "POST", f"/drives/{drive_id}/items/{item_id}/invite",
            json_body=body,
        ) or {}

    # ---- Outlook mail ---------------------------------------------------
    #
    # Microsoft Graph mail surface, delegated as Avery. This replaces
    # Superhuman MCP on the work-account critical path: when Superhuman is
    # unreachable (subprocess MCP-bridge gap), the
    # session can now reach Outlook directly without a "MCPs unavailable"
    # surrender.
    #
    # Per shared_prompts.py "EMAIL DRAFT MANAGEMENT (ALWAYS UPDATE, NEVER
    # DUPLICATE)": create_draft is the create path, update_draft is the
    # PATCH path, and there is deliberately NO send_mail (no-draft) helper —
    # all sends go through a saved draft so the pretooluse_email_send hook
    # can require a human ack before send_draft fires.

    def _mail_recipients(
        self, addrs: list[str] | str | None,
    ) -> list[dict[str, Any]]:
        """Format an email address (or list) into Graph's recipients shape.

        Graph wants ``[{"emailAddress": {"address": "x@y"}}, ...]``. None /
        empty list / empty string all collapse to ``[]`` so callers can pass
        through optional cc/bcc fields without conditional shaping.
        """
        if not addrs:
            return []
        if isinstance(addrs, str):
            addrs = [addrs]
        return [
            {"emailAddress": {"address": a}}
            for a in addrs if a
        ]

    def search_mail(
        self, query: str, *, top: int = 25,
    ) -> list[dict[str, Any]]:
        """Search /me/messages for ``query`` (Graph KQL).

        Returns the ``value`` array. Use this when looking for a specific
        thread by subject / sender / body text — same shape as Superhuman's
        query_email_and_calendar but scoped to the Outlook mailbox.
        """
        params = urllib.parse.urlencode({
            "$search": f'"{query}"',
            "$top": str(top),
        })
        resp = self._graph_call("GET", f"/me/messages?{params}")
        return resp.get("value", []) if isinstance(resp, dict) else []

    def sweep_mail(
        self, terms: list[str], *, top_per_term: int = 50, days: int | None = None,
    ) -> list[dict[str, Any]]:
        """Multi-term mail sweep, deduped by conversation, newest first.

        THE primitive for "did anyone email about X?" questions. A single
        $search is relevance-ranked and buries recent internal threads under
        newsletters, so a thread that DOES match can fall below the cutoff
        and look nonexistent. This unions several term variants, keeps one
        row per conversation (the newest), and sorts by recency so real
        threads surface. Pass morphological variants ('invoice',
        'invoices', 'billing') — Graph matches word stems, not substrings.

        Returns compact dicts: {conversation_id, received, from, subject,
        preview, id, matched_term}.
        """
        by_conv: dict[str, dict[str, Any]] = {}
        cutoff = None
        if days:
            from datetime import datetime, timedelta, timezone
            cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        for term in terms:
            try:
                hits = self.search_mail(term, top=top_per_term)
            except Exception:
                continue
            for m in hits:
                recv = m.get("receivedDateTime") or ""
                if cutoff and recv < cutoff:
                    continue
                conv = m.get("conversationId") or m.get("id") or ""
                row = {
                    "conversation_id": conv,
                    "received": recv,
                    "from": actual_sender(m)["address"],
                    "subject": m.get("subject") or "",
                    "preview": (m.get("bodyPreview") or "").replace("\n", " ")[:160],
                    "id": m.get("id"),
                    "matched_term": term,
                }
                cur = by_conv.get(conv)
                if cur is None or recv > cur["received"]:
                    row["matched_term"] = (
                        f"{cur['matched_term']},{term}"
                        if cur and term not in cur["matched_term"] else
                        (cur["matched_term"] if cur else term)
                    )
                    by_conv[conv] = row
                elif term not in cur["matched_term"]:
                    cur["matched_term"] += f",{term}"
        return sorted(by_conv.values(), key=lambda r: r["received"], reverse=True)

    def list_conversation(self, conversation_id: str, *, top: int = 30) -> list[dict[str, Any]]:
        """Every message in one conversation, oldest→newest.

        Deterministic follow-up for "any replies / feedback on the thread
        where we sent X?" — find our sent message, take its conversationId,
        list the whole thread. No keyword guessing involved.
        """
        params = urllib.parse.urlencode({
            "$filter": f"conversationId eq '{conversation_id}'",
            "$top": str(top),
            "$select": "id,receivedDateTime,subject,from,sender,toRecipients,ccRecipients,bodyPreview,isDraft",
        })
        resp = self._graph_call("GET", f"/me/messages?{params}")
        msgs = resp.get("value", []) if isinstance(resp, dict) else []
        return sorted(msgs, key=lambda m: m.get("receivedDateTime") or "")

    def list_mail(
        self, folder: str = "inbox", *, top: int = 25,
    ) -> list[dict[str, Any]]:
        """List the most-recent messages in a mail folder.

        ``folder`` is a well-known folder name (inbox / drafts / sentitems /
        deleteditems / junkemail) or a folder id. Ordered by receivedDateTime
        desc so the newest message is at index 0.
        """
        params = urllib.parse.urlencode({
            "$top": str(top),
            "$orderby": "receivedDateTime desc",
        })
        resp = self._graph_call(
            "GET",
            f"/me/mailFolders/{urllib.parse.quote(folder, safe='')}/messages?{params}",
        )
        return resp.get("value", []) if isinstance(resp, dict) else []

    def get_mail(self, message_id: str) -> dict[str, Any]:
        """Fetch one message by id, including body content."""
        return self._graph_call(
            "GET", f"/me/messages/{urllib.parse.quote(message_id, safe='')}",
        ) or {}

    ATTACHMENT_META_FIELDS = "id,name,contentType,size,isInline"

    def get_mail_with_attachments(self, message_id: str) -> dict[str, Any]:
        """``get_mail`` plus the message's attachment METADATA, in ONE Graph
        round trip: ``$expand=attachments($select=<metadata fields>)``.

        The nested ``$select`` keeps ``contentBytes`` out of the response
        (verified against live Graph: a draft carrying 5 PDFs,
        ~4 MB, came back in 0.16 s with metadata only). The returned dict
        always has an ``attachments`` list, shaped like ``list_attachments``.

        Errors raise exactly as ``get_mail`` does (the draft-status poll reads
        a 404 as "this draft id is gone"). A 400 — Graph refusing the expand
        itself — falls back to the two separate calls.
        """
        mid = (message_id or "").strip()
        params = urllib.parse.urlencode({
            "$expand": f"attachments($select={self.ATTACHMENT_META_FIELDS})",
        })
        try:
            m = self._graph_call(
                "GET",
                f"/me/messages/{urllib.parse.quote(mid, safe='')}?{params}",
            ) or {}
        except GraphDegraded:
            raise
        except GraphAPIError as e:
            if "HTTP 400" not in str(e):
                raise
            m = dict(self.get_mail(mid))
            m["attachments"] = self.list_attachments(mid) if m else []
            return m
        if not isinstance(m, dict):
            m = {}
        if not isinstance(m.get("attachments"), list):
            m["attachments"] = self.list_attachments(mid) if m else []
        return m

    def list_attachments(self, message_id: str) -> list[dict[str, Any]]:
        """Attachment METADATA for a message (name, size, contentType, inline).

        Metadata only — we don't pull the bytes here (the thread card just shows
        the chip; download is a separate, explicit fetch). Best-effort: returns
        [] on any error so a thread render never fails over a bad attachment.
        """
        mid = (message_id or "").strip()
        if not mid:
            return []
        try:
            params = urllib.parse.urlencode({
                "$select": "id,name,contentType,size,isInline",
            })
            resp = self._graph_call(
                "GET",
                f"/me/messages/{urllib.parse.quote(mid, safe='')}/attachments?{params}",
            )
        except Exception:  # noqa: BLE001 — best-effort
            return []
        return resp.get("value", []) if isinstance(resp, dict) else []

    def add_file_attachment(
        self, message_id: str, *, name: str, content: bytes,
        content_type: str | None = None,
    ) -> dict[str, Any]:
        """Attach a file to a draft (small-attachment path, < 3 MB).

        Graph's simple /attachments POST caps at ~3 MB; larger files need an
        upload session (not implemented — callers should surface a size error).
        Returns the created attachment resource (id/name/size)."""
        mid = (message_id or "").strip()
        if not mid:
            raise ValueError("message_id required")
        import base64 as _b64
        body = {
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": name or "attachment",
            "contentBytes": _b64.b64encode(content).decode("ascii"),
        }
        if content_type:
            body["contentType"] = content_type
        return self._graph_call(
            "POST",
            f"/me/messages/{urllib.parse.quote(mid, safe='')}/attachments",
            json_body=body,
        ) or {}

    def delete_attachment(self, message_id: str, attachment_id: str) -> None:
        mid = (message_id or "").strip()
        aid = (attachment_id or "").strip()
        if not (mid and aid):
            raise ValueError("message_id and attachment_id required")
        self._graph_call(
            "DELETE",
            f"/me/messages/{urllib.parse.quote(mid, safe='')}"
            f"/attachments/{urllib.parse.quote(aid, safe='')}",
            expect_json=False,
        )

    def get_attachment_content(
        self, message_id: str, attachment_id: str,
    ) -> tuple[str, str, bytes]:
        """Fetch one attachment's bytes for download/preview. Returns
        (name, content_type, raw_bytes). Works for fileAttachment (has
        base64 contentBytes on the resource)."""
        import base64 as _b64
        mid = urllib.parse.quote((message_id or "").strip(), safe="")
        aid = urllib.parse.quote((attachment_id or "").strip(), safe="")
        resp = self._graph_call("GET", f"/me/messages/{mid}/attachments/{aid}") or {}
        name = resp.get("name") or "attachment"
        ctype = resp.get("contentType") or "application/octet-stream"
        raw = b""
        cb = resp.get("contentBytes")
        if cb:
            raw = _b64.b64decode(cb)
        return name, ctype, raw

    # The reply watcher's default projection: enough to spot new inbound mail.
    CONVERSATION_SELECT = (
        "id,conversationId,receivedDateTime,subject,from,sender,bodyPreview,isDraft"
    )

    def list_conversation_messages(
        self, conversation_id: str, *, top: int = 25, select: str | None = None,
    ) -> list[dict[str, Any]]:
        """All messages in one Outlook conversation (thread), newest first.

        Used to watch a sent thread for replies: filter by conversationId and
        read receivedDateTime / from / sender so the caller can spot inbound
        messages that arrived after it last looked.

        ``select`` overrides the ``$select`` projection. The draft-thread card
        asks for body + recipients here so it needs ONE call for the whole
        thread instead of one get_mail per row (slow_diag9 s.2).
        """
        cid = (conversation_id or "").strip()
        if not cid:
            return []
        # Graph OData string literals escape a single quote by doubling it.
        safe = cid.replace("'", "''")
        # NOTE: Graph rejects $filter on conversationId combined with $orderby
        # ("InefficientFilter" / HTTP 400), so we DON'T order server-side —
        # fetch the filtered set and sort newest-first in Python.
        params = urllib.parse.urlencode({
            "$filter": f"conversationId eq '{safe}'",
            "$top": str(top),
            "$select": (select or "").strip() or self.CONVERSATION_SELECT,
        })
        resp = self._graph_call("GET", f"/me/messages?{params}")
        msgs = resp.get("value", []) if isinstance(resp, dict) else []
        msgs.sort(key=lambda m: m.get("receivedDateTime") or "", reverse=True)
        return msgs

    def list_drafts(self, *, top: int = 50) -> list[dict[str, Any]]:
        """List existing draft messages.

        Used to honor the "UPDATE, NEVER DUPLICATE" rule from
        shared_prompts.py: before creating a new draft to recipient X,
        scan list_drafts() for an existing draft to X and PATCH it
        instead.
        """
        params = urllib.parse.urlencode({
            "$top": str(top),
            "$orderby": "lastModifiedDateTime desc",
        })
        resp = self._graph_call(
            "GET", f"/me/mailFolders/drafts/messages?{params}",
        )
        return resp.get("value", []) if isinstance(resp, dict) else []

    def create_draft(
        self,
        *,
        to: list[str] | str | None = None,
        subject: str | None = None,
        body: str,
        cc: list[str] | str | None = None,
        bcc: list[str] | str | None = None,
        body_type: str = "HTML",
        in_reply_to: str | None = None,
        reply_all: bool = True,
        body_is_html: bool = False,
    ) -> dict[str, Any]:
        """Create a draft message. Returns the new draft (id + webLink).

        Does NOT send. The send_draft method is the only path to actually
        transmit, and the pretooluse_email_send hook gates that on a human
        ack.

        ``in_reply_to`` is the message id of an existing thread to reply
        within. It defaults to REPLY-ALL (``/createReplyAll``) so the draft
        keeps every original To + Cc recipient — Avery's standing preference for
        replies. Graph auto-populates the recipients; we then PATCH only the
        body (and subject/recipients ONLY if the caller passes them explicitly,
        so reply-all's recipient set is preserved by default). Pass
        ``reply_all=False`` for a sender-only reply.
        """
        if in_reply_to:
            endpoint = "createReplyAll" if reply_all else "createReply"
            reply = self._graph_call(
                "POST",
                f"/me/messages/{urllib.parse.quote(in_reply_to, safe='')}/{endpoint}",
            ) or {}
            reply_id = reply.get("id")
            if not reply_id:
                raise GraphAPIError(f"{endpoint} returned no message id: {reply}")
            # Override the auto "On <date> X wrote:" body; leave recipients as
            # reply-all populated them unless the caller explicitly set some.
            patch: dict[str, Any] = {
                "body": body, "body_type": body_type, "body_is_html": body_is_html,
            }
            if subject is not None:
                patch["subject"] = subject
            if to is not None:
                patch["to"] = to
            if cc is not None:
                patch["cc"] = cc
            if bcc is not None:
                patch["bcc"] = bcc
            return self.update_draft(reply_id, **patch)

        message_body = {
            "subject": subject or "",
            "body": {
                "contentType": body_type,
                "content": _prep_body(body, body_type, body_is_html),
            },
            "toRecipients": self._mail_recipients(to),
            "ccRecipients": self._mail_recipients(cc),
            "bccRecipients": self._mail_recipients(bcc),
        }
        return self._graph_call(
            "POST", "/me/messages", json_body=message_body,
        ) or {}

    def update_draft(
        self,
        message_id: str,
        *,
        to: list[str] | str | None = None,
        subject: str | None = None,
        body: str | None = None,
        cc: list[str] | str | None = None,
        bcc: list[str] | str | None = None,
        body_type: str = "HTML",
        body_is_html: bool = False,
    ) -> dict[str, Any]:
        """PATCH an existing draft. Only the fields you pass are updated.

        The 'UPDATE, NEVER DUPLICATE' contract: if you're about to draft to
        a recipient who already has an open draft, find that draft id with
        list_drafts() and call this instead of create_draft().
        """
        patch: dict[str, Any] = {}
        if subject is not None:
            patch["subject"] = subject
        if body is not None:
            patch["body"] = {
                "contentType": body_type,
                "content": _prep_body(body, body_type, body_is_html),
            }
        if to is not None:
            patch["toRecipients"] = self._mail_recipients(to)
        if cc is not None:
            patch["ccRecipients"] = self._mail_recipients(cc)
        if bcc is not None:
            patch["bccRecipients"] = self._mail_recipients(bcc)
        return self._graph_call(
            "PATCH",
            f"/me/messages/{urllib.parse.quote(message_id, safe='')}",
            json_body=patch,
        ) or {}

    def send_draft(self, message_id: str) -> None:
        """Transmit a saved draft. The pretooluse_email_send hook gates
        this on a human ack at the runner layer — DO NOT call this without
        confirming Avery has reviewed the draft."""
        self._graph_call(
            "POST",
            f"/me/messages/{urllib.parse.quote(message_id, safe='')}/send",
            expect_json=False,
        )

    def delete_message(self, message_id: str) -> None:
        """Delete a message (used to discard a draft). DELETE /me/messages/{id}
        moves it to Deleted Items. Safe on a draft — nothing was sent."""
        self._graph_call(
            "DELETE",
            f"/me/messages/{urllib.parse.quote(message_id, safe='')}",
            expect_json=False,
        )

    # ---- Outlook calendar -----------------------------------------------
    #
    # Replaces Google Calendar on the work-account critical path. Same
    # "calendar first, then propose" feedback applies: never commit Avery
    # to a time before checking list_calendar_events / find_meeting_times.

    def _calendar_attendees(
        self,
        attendees: list[dict[str, Any] | str] | None,
    ) -> list[dict[str, Any]]:
        """Format an attendee list into Graph's attendee shape.

        Accepts either bare email strings or {email, name?, type?} dicts so
        callers can mix internal AAD users with external invites without
        pre-shaping the list themselves.
        """
        if not attendees:
            return []
        out: list[dict[str, Any]] = []
        for a in attendees:
            if isinstance(a, str):
                out.append({
                    "emailAddress": {"address": a},
                    "type": "required",
                })
                continue
            email = a.get("email") or a.get("address")
            if not email:
                continue
            entry: dict[str, Any] = {
                "emailAddress": {"address": email},
                "type": a.get("type", "required"),
            }
            if a.get("name"):
                entry["emailAddress"]["name"] = a["name"]
            out.append(entry)
        return out

    def list_calendar_events(
        self,
        *,
        start: str,
        end: str,
        top: int = 50,
        time_zone: str | None = None,
    ) -> list[dict[str, Any]]:
        """Events between ``start`` and ``end`` (ISO 8601 datetimes).

        Uses /me/calendarView so recurring events are expanded into
        instances within the window (raw /me/events returns the master
        series only, which is rarely what the caller wants).
        ``time_zone`` formats the response AND, when the bound carries no
        zone of its own, pins the window — see _window_bound_iso for why
        that second half had to be added by hand.
        """
        if time_zone:
            start = _window_bound_iso(start, time_zone)
            end = _window_bound_iso(end, time_zone)
        params = urllib.parse.urlencode({
            "startDateTime": start,
            "endDateTime": end,
            "$top": str(top),
            "$orderby": "start/dateTime",
        })
        headers_extra = {}
        if time_zone:
            headers_extra["Prefer"] = f'outlook.timezone="{time_zone}"'
        resp = self._graph_call(
            "GET",
            f"/me/calendarView?{params}",
            extra_headers=headers_extra or None,
        )
        events = resp.get("value", []) if isinstance(resp, dict) else []
        # DETERMINISTIC RENDERING: stamp each event with a
        # code-computed local label — "Fri Jul 24, 10:00 AM - 11:00 AM PDT".
        # Models get weekdays wrong when they derive them by hand. Same principle as the
        # email FROM fix: the model points at events; code renders dates.
        tz = time_zone or "America/Los_Angeles"
        for ev in events:
            ev["local_label"] = _event_local_label(ev, tz)
        return events

    def get_event(self, event_id: str) -> dict[str, Any]:
        """Fetch one calendar event by id."""
        return self._graph_call(
            "GET", f"/me/events/{urllib.parse.quote(event_id, safe='')}",
        ) or {}

    def create_event(
        self,
        *,
        subject: str,
        start: str,
        end: str,
        attendees: list[dict[str, Any] | str] | None = None,
        body: str | None = None,
        location: str | None = None,
        time_zone: str = "America/Los_Angeles",
        body_type: str = "HTML",
        is_online_meeting: bool = False,
        allow_forwarding: bool = True,
    ) -> dict[str, Any]:
        """Create a calendar event. Returns the new event dict.

        ``start`` / ``end`` are ISO datetimes; ``time_zone`` is how Graph
        interprets them (PT default matches Avery's primary working zone).
        ``is_online_meeting=True`` provisions a Teams meeting URL — useful
        for the "calendar first, then propose" recipe when Avery agrees to
        a slot and a Teams link should auto-attach.

        ``allow_forwarding`` (default True) lets invited
        guests forward the invite and bring other people. Exchange's own
        default happens to allow it, but an inherited default is not a
        guarantee: we write PidLidAppointmentNotAllowForward explicitly so
        every event Neo books says so on the record. Pass False only when
        someone asks for a closed invite.
        """
        event: dict[str, Any] = {
            "subject": subject,
            "start": {"dateTime": start, "timeZone": time_zone},
            "end": {"dateTime": end, "timeZone": time_zone},
            "attendees": self._calendar_attendees(attendees),
            "allowNewTimeProposals": True,
            "singleValueExtendedProperties": [{
                "id": NOT_ALLOW_FORWARD_PROP,
                "value": "false" if allow_forwarding else "true",
            }],
        }
        if body is not None:
            event["body"] = {"contentType": body_type, "content": body}
        if location:
            event["location"] = {"displayName": location}
        if is_online_meeting:
            event["isOnlineMeeting"] = True
            event["onlineMeetingProvider"] = "teamsForBusiness"
        return self._graph_call(
            "POST", "/me/events", json_body=event,
        ) or {}

    def update_event(
        self,
        event_id: str,
        *,
        subject: str | None = None,
        start: str | None = None,
        end: str | None = None,
        time_zone: str = "America/Los_Angeles",
        attendees: list[dict[str, Any] | str] | None = None,
        body: str | None = None,
        body_type: str = "HTML",
        location: str | None = None,
    ) -> dict[str, Any]:
        """PATCH an event. Only fields you pass are updated."""
        patch: dict[str, Any] = {}
        if subject is not None:
            patch["subject"] = subject
        if start is not None:
            patch["start"] = {"dateTime": start, "timeZone": time_zone}
        if end is not None:
            patch["end"] = {"dateTime": end, "timeZone": time_zone}
        if attendees is not None:
            patch["attendees"] = self._calendar_attendees(attendees)
        if body is not None:
            patch["body"] = {"contentType": body_type, "content": body}
        if location is not None:
            patch["location"] = {"displayName": location}
        return self._graph_call(
            "PATCH",
            f"/me/events/{urllib.parse.quote(event_id, safe='')}",
            json_body=patch,
        ) or {}

    def delete_event(self, event_id: str) -> None:
        """Delete a calendar event. 204 No Content from Graph."""
        self._graph_call(
            "DELETE",
            f"/me/events/{urllib.parse.quote(event_id, safe='')}",
            expect_json=False,
        )

    def find_meeting_times(
        self,
        *,
        attendees: list[dict[str, Any] | str],
        duration_minutes: int,
        time_window_start: str,
        time_window_end: str,
        time_zone: str = "America/Los_Angeles",
        max_candidates: int = 10,
    ) -> dict[str, Any]:
        """Ask Graph for free time slots across attendees' calendars.

        Maps to /me/findMeetingTimes. Use this to honor the
        "calendar first, then propose" feedback: before suggesting times
        to Avery, ask Graph for slots that are free for ALL attendees,
        then surface 2-3 options for him to pick.
        """
        hours = duration_minutes // 60
        minutes = duration_minutes % 60
        duration_iso = f"PT{hours}H{minutes}M" if minutes else f"PT{hours}H"
        body = {
            "attendees": self._calendar_attendees(attendees),
            "timeConstraint": {
                "timeslots": [{
                    "start": {
                        "dateTime": time_window_start,
                        "timeZone": time_zone,
                    },
                    "end": {
                        "dateTime": time_window_end,
                        "timeZone": time_zone,
                    },
                }],
            },
            "meetingDuration": duration_iso,
            "maxCandidates": max_candidates,
        }
        return self._graph_call(
            "POST", "/me/findMeetingTimes", json_body=body,
        ) or {}

    # ---- mirror plan ----------------------------------------------------

    def classify_permission_emails(
        self, emails: list[str],
    ) -> dict[str, list[str | dict[str, Any]]]:
        """Split a permission email list into internal vs guest categories.

        For each email, call resolve_user(). Resolved → internal (with AAD
        user object). Unresolved → guest invite needed. Used by the mirror
        plan so Avery can see who's about to get a guest invite vs a
        same-tenant share before any state changes.
        """
        internal: list[dict[str, Any]] = []
        guests: list[str] = []
        for email in emails:
            user = self.resolve_user(email)
            if user is None:
                guests.append(email)
            else:
                internal.append({
                    "email": email,
                    "aad_user_id": user.get("id"),
                    "display_name": user.get("displayName"),
                })
        return {"internal": internal, "guest_invites": guests}

    def mirror_drive_folder_to_sharepoint(
        self,
        *,
        sp_site_id: str,
        sp_parent_id: str,
        folder_name: str,
        files: list[dict[str, Any]],
        permission_emails: list[str],
        role: str = "read",
        send_invitation: bool = True,
        drive_folder_id: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """Mirror a (pre-enumerated) Drive folder to SharePoint.

        Caller responsibilities:
          - Enumerate the Drive folder using the Drive MCP (the Slack channel's
            Drive surface) and pass each file as a dict with keys
            ``name``, ``size``, and ``content`` (bytes or callable
            returning bytes). The mirror function does NOT read Drive
            itself — that's a separate connector.
          - Pass ``permission_emails`` derived from the Drive folder's
            permissions; mirror_drive_folder classifies them.

        Returns a plan dict with the same shape regardless of dry_run.
        When dry_run=True (the default), no POST / PUT calls hit Graph —
        the function only does GETs to resolve_user(). When dry_run=False,
        it creates the folder, uploads each file, and grants permissions
        in one pass; the returned dict carries the created folder's item
        id and the upload counts.

        Per Avery's "don't auto-act on shared-state changes" feedback,
        dry_run defaults to True. Slack callers should post the plan and
        wait for an explicit ✅ / "confirm" before calling again with
        dry_run=False.
        """
        # Classify recipients first — this is read-only and gives the
        # caller a clear picture of who's getting a guest invite vs a
        # direct grant before any write happens.
        classification = self.classify_permission_emails(permission_emails)

        plan: dict[str, Any] = {
            "dry_run": dry_run,
            "drive_folder_id": drive_folder_id,
            "would_create_folder": {
                "name": folder_name,
                "under_site_id": sp_site_id,
                "under_parent_id": sp_parent_id,
            },
            "would_copy_files": [
                {"name": f.get("name"), "size": f.get("size")}
                for f in files
            ],
            "would_share_with": classification,
            "role": role,
            "send_invitation": send_invitation,
            "executed": False,
        }

        if dry_run:
            return plan

        # Execution path. Resolve site → drive, then create the folder,
        # upload files, and grant permissions. We do NOT short-circuit
        # on partial failures: upload errors are recorded per file so
        # the caller can decide whether to retry just the failures
        # rather than re-mirroring the whole folder.
        drive = self.get_drive_root(sp_site_id)
        drive_id = drive.get("id")
        if not drive_id:
            raise GraphAPIError(
                f"get_drive_root({sp_site_id}) returned no drive id; "
                f"cannot mirror."
            )
        created = self.create_folder(drive_id, sp_parent_id, folder_name)
        folder_item_id = created.get("id")
        if not folder_item_id:
            raise GraphAPIError(
                f"create_folder did not return an item id: {created}"
            )

        upload_results: list[dict[str, Any]] = []
        for f in files:
            content = f.get("content")
            if callable(content):
                content = content()
            if not isinstance(content, (bytes, bytearray)):
                upload_results.append({
                    "name": f.get("name"),
                    "ok": False,
                    "error": "content missing or not bytes",
                })
                continue
            try:
                up = self.upload_file(
                    drive_id, folder_item_id, f["name"], bytes(content),
                )
                upload_results.append({
                    "name": f.get("name"),
                    "ok": True,
                    "item_id": up.get("id"),
                })
            except GraphAPIError as e:
                upload_results.append({
                    "name": f.get("name"),
                    "ok": False,
                    "error": str(e),
                })

        # Single /invite call carries all recipients — Graph batches the
        # notification emails internally, which is friendlier than N
        # separate share notifications hitting a guest's inbox.
        all_recipients = (
            [c["email"] for c in classification["internal"]]
            + list(classification["guest_invites"])
        )
        permission_grant: dict[str, Any] | None = None
        if all_recipients:
            permission_grant = self.add_permission(
                drive_id, folder_item_id, all_recipients,
                role=role, send_invitation=send_invitation,
            )

        plan["executed"] = True
        plan["drive_id"] = drive_id
        plan["folder_item_id"] = folder_item_id
        plan["upload_results"] = upload_results
        plan["upload_count_ok"] = sum(1 for r in upload_results if r["ok"])
        plan["upload_count_failed"] = sum(
            1 for r in upload_results if not r["ok"]
        )
        plan["permission_grant"] = permission_grant
        return plan


class GraphAppOnlyClient(GraphClient):
    """Client-credentials (application-permission) Graph client.

    Mints app-only tokens for the m365 OAuth client (MICROSOFT_CLIENT_ID/
    _SECRET/_TENANT_ID env, falling back to m365_oauth_client.json) with
    scope=https://graph.microsoft.com/.default. Tokens live in memory only —
    no token file, no flag: the app registration's admin-consented
    APPLICATION permissions are the authorization. Graph calls 403 until the
    needed application permission (e.g. Contacts.ReadWrite for the
    Google→O365 contacts migration) is granted + consented in Entra.

    Use the ``user=`` kwarg on mailbox methods (list_contacts,
    create_contact) — /me is meaningless on an app-only token.
    """

    def __init__(self, *, graph_base: str = GRAPH_BASE,
                 now_fn: Callable[[], float] = time.time):
        super().__init__(graph_base=graph_base, require_flag=False,
                         now_fn=now_fn)

    turn_as = "app"

    def _mint(self) -> dict[str, Any]:
        if turn_http.in_turn():
            return GraphClient._load_token(self)
        # Org settings, then MICROSOFT_* env, then m365_oauth_client.json
        # (M365_OAUTH_CLIENT_PATH overrides), per missing field; the secret is
        # the ONE resolver sign-in also uses, vault first (a vault-card
        # rotation kept sending the expired secret when this skipped the
        # vault: AADSTS7000222).
        from neo.core.conn_providers.microsoft import app_only as _app_only
        tenant, client_id, client_secret = _app_only(files=True)
        if not (client_id and client_secret and tenant):
            raise GraphCredentialError(
                "app-only Graph needs client_id + client_secret + tenant_id "
                "(org settings, MICROSOFT_* env or m365_oauth_client.json)"
            )
        form = {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
            "scope": "https://graph.microsoft.com/.default",
        }
        status, body, _ = self._http_request(
            "POST",
            TOKEN_ENDPOINT_TEMPLATE.format(tenant=tenant),
            data=urllib.parse.urlencode(form).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if status != 200:
            raise GraphCredentialError(
                f"app-only token mint failed: HTTP {status}: {body[:300]}"
            )
        fresh = json.loads(body)
        fresh["expires_at"] = int(self._now()) + int(fresh.get("expires_in", 3599))
        self._token = fresh
        return fresh

    # In-memory token lifecycle: mint on first use, re-mint on expiry/401.
    def _load_token(self) -> dict[str, Any]:
        return self._token or self._mint()

    def _refresh_token(self) -> dict[str, Any]:
        return self._mint()

    def _save_token(self, token: dict[str, Any]) -> None:  # never persisted
        self._token = token


def admin_user() -> str:
    """UPN of the org's privileged M365 admin identity: env
    NEO_ADMIN_USER / ECHO_ADMIN_USER, else org setting ``m365_admin_user``,
    else '' (only the dedicated admin token slot is then consulted)."""
    env = (env_get("NEO_ADMIN_USER") or "").strip()
    if env:
        return env.lower()
    try:
        from neo.domain.org_people import setting
        return setting("m365_admin_user").lower()
    except Exception:  # noqa: BLE001
        return ""


def client_for(person: str | None, **kwargs) -> "GraphClient | None":
    """GraphClient on ``person``'s OWN Microsoft 365 connection, or None.

    Use this, not a bare ``GraphClient()``, for anything personal a surface
    reads or does on a viewer's behalf: their correspondents (/me/people),
    their calendar, their RSVPs, their OneDrive. A bare client is the PRIMARY
    user's mailbox, so handing it to whoever asked shows them his. None means
    "this person has not connected Microsoft 365" — the caller shows a connect
    nudge or an empty lane, never falls back. Company-wide reads (the tenant
    directory) are a different thing and may keep the default client."""
    if turn_http.in_turn():
        from neo.domain import capabilities
        if not any(a.protocol == "microsoft_graph" for a in capabilities.held_accounts("mail", person)):
            return None
        c = GraphClient(**kwargs)
        c.turn_person = (person or "").strip().lower() or "nobody"
        return c
    from neo.core import connections
    tp = connections.own_token_path(person, "ms_graph")
    if tp is None:
        return None
    return GraphClient(token_path=tp, **kwargs)


def admin_client(**kwargs) -> "GraphClient":
    """GraphClient bound to the privileged admin identity (``admin_user()``).

    Use for directory/provisioning operations that require an admin role —
    create_user, delete_user, set_account_enabled, reset_password,
    subscribedSkus/assignLicense — which fail (403) on the primary user's
    everyday token because that account holds no directory role. The admin
    account is just another of the primary user's accounts (no special slot):
    its token lives in its per-user connection namespace, resolved via
    connections.token_path.

    IDENTITY-ALIAS TRAP: connections.canonical_user() maps a
    secondary login back to its owner, so token_path(<admin upn>) resolves to
    PRIMARY_USER and returns the primary's LEGACY FLAT token — the exact identity
    this function exists to avoid. That would silently run admin calls
    with the primary's lesser role, and Global-Admin-only calls would 403. So: whenever
    the resolver lands on the primary's flat token, prefer the dedicated
    ADMIN_TOKEN_PATH if that file exists. Verify with
    ``admin_client()._graph_call("GET", "/me?$select=userPrincipalName")``
    before concluding an operation is out of reach.
    """
    if turn_http.in_turn():
        c = GraphClient(**kwargs)
        c.turn_as = "admin"
        return c
    resolved: Path | None = None
    try:
        from neo.core import connections  # noqa: WPS433
        upn = admin_user()
        if not upn:
            raise LookupError("m365_admin_user not configured")
        resolved = Path(connections.token_path(upn, "ms_graph"))
        # A resolved path equal to the primary's flat token means the alias
        # collapsed the admin account into the primary; that token is NOT the admin identity.
        if resolved == Path(DEFAULT_TOKEN_PATH) and Path(ADMIN_TOKEN_PATH).exists():
            resolved = None
        else:
            fp = connections.flag_path(upn, "ms_graph")
            if fp is not None:
                kwargs.setdefault("flag_path", fp)
    except Exception:
        resolved = None
    if resolved is not None:
        kwargs.setdefault("token_path", resolved)
    else:
        # Dedicated slot: the only file that actually holds the admin account's token.
        kwargs.setdefault("token_path", ADMIN_TOKEN_PATH)
        kwargs.setdefault("flag_path", ADMIN_FLAG_PATH)
    return GraphClient(**kwargs)


def _window_bound_iso(raw: str, tz_name: str) -> str:
    """Pin a calendarView window bound to ``tz_name`` when it carries no zone.

    /me/calendarView interprets a naive startDateTime/endDateTime as UTC. The
    ``Prefer: outlook.timezone`` header only changes how the RESPONSE is
    formatted -- it does NOT reinterpret the window, though the docstring here
    claimed it did. So a caller asking for a Pacific wall-clock day
    ("2026-10-02T00:00:00" + time_zone="America/Los_Angeles") actually got
    17:00 the day before -> 17:00 that day Pacific: every event after 5pm PDT
    fell OUTSIDE the window, and the previous evening's events fell inside it.

    A real 5:45pm event was invisible both to the schedule
    card's own "ground truth" availability view (ScheduleCard sends a naive
    local 00:00->23:59 day) and to every ad-hoc availability check written
    from the documented snippet. Same handler asked getSchedule for the
    attendees with an explicit timeZone, so one response mixed two windows
    seven hours apart -- Neo could call a slot free that Avery was busy in.

    Aware bounds (trailing Z or an explicit +/-HH:MM) are already unambiguous
    and pass through untouched, so every UTC-isoformat caller is unchanged.
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return raw          # not a datetime we parse -- send it untouched
    if dt.tzinfo is not None:
        return raw          # caller was explicit; respect it
    try:
        return dt.replace(tzinfo=ZoneInfo(tz_name)).isoformat()
    except (ZoneInfoNotFoundError, ValueError):
        return raw          # unknown zone name -> Graph's UTC default


def _event_local_label(ev: dict, tz_name: str) -> str:
    """Human label for a Graph event, computed by CODE, never by the model:
    "Fri Jul 24, 10:00 AM - 11:00 AM PDT". Weekday mistakes in model output
    are a solved class once callers quote this verbatim."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    try:
        tz = ZoneInfo(tz_name)
        def parse(part):
            raw = ((ev.get(part) or {}).get("dateTime") or "")[:26]
            zone = (ev.get(part) or {}).get("timeZone") or "UTC"
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ZoneInfo(zone if zone != "tzone://Microsoft/Custom" else "UTC"))
            return dt.astimezone(tz)
        s, e = parse("start"), parse("end")
        fmt = lambda d: d.strftime("%-I:%M %p").lstrip("0")
        day = s.strftime("%a %b %-d")
        if (s.date(), s.hour, s.minute, e.hour, e.minute) and ev.get("isAllDay"):
            return f"{day} (all day {tz.key.split('/')[-1]})"
        return f"{day}, {fmt(s)} - {fmt(e)} {s.strftime('%Z')}"
    except Exception:  # noqa: BLE001 — label is best-effort garnish
        return ""
