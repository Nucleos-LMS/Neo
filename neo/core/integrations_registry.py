"""Integration registry for the web app's /integrations dashboard.

Single source of truth for every credential/flag pair Neo currently
holds under the instance's credentials dir (``paths.creds_dir()``). The web app routes
read this list to render the dashboard, run refresh / disconnect /
rotate-key actions, and link back to the per-provider OAuth start
routes.

Constraints (from the integrations-dashboard bug ticket):

* Reads / writes the SAME credentials dir the domain wrappers use; no
  new storage location.
* Disconnect is reversible — token + flag are MOVED into ``.disconnected/``
  with a timestamped name. The original wrappers' ``*Disabled`` exceptions
  then surface cleanly.
* No token values, refresh tokens, or API keys are ever logged or
  returned in status payloads. The dashboard renders ``rotated 5 min
  ago``, never the secret itself.
* The turn-account read ACL is re-applied on every freshly-written token /
  flag so a flag toggle from the dashboard preserves it.

The credentials directory resolves through ``neo.core.paths.creds_dir()``
(env ``NEO_CREDS_DIR`` first -- the test
suite uses it to isolate from production paths -- then the org setting).
"""
from __future__ import annotations

import base64
import calendar
import contextlib
import fcntl
import http.client
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from neo.core.branding import assistant_name as _brand
from neo.core import net_reach
from neo.core.service_api import own_address

log = logging.getLogger("neo.integrations_registry")


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

# The OS account turns run as (previously a since-deleted OS
# account — every setfacl against it was a silent no-op; see neo/core/vault_acl.py).
from neo.core.vault_acl import TURN_ACCOUNT as ACL_READ_USER  # noqa: E402


def creds_dir() -> Path:
    """Return the credentials dir (``paths.creds_dir()``).

    Resolved per call (not cached) so a test that sets the env var inside
    a fixture and a different test that doesn't both see the right dir.
    """
    from neo.core.paths import creds_dir as _creds_dir
    return _creds_dir()


def _connections():
    """Import the per-user connections resolver lazily (import cycle)."""
    from neo.core import connections  # noqa: WPS433
    return connections


def disconnected_dir() -> Path:
    return creds_dir() / ".disconnected"


# ---------------------------------------------------------------------------
# Integration record
# ---------------------------------------------------------------------------


@dataclass
class Integration:
    """One row on the /integrations dashboard.

    ``token_file`` / ``flag_file`` / ``oauth_client_file`` are stored as
    bare filenames (no directory). They get resolved against
    ``creds_dir()`` on every access so a mid-test env override stays
    effective. Filenames-only also means the disconnect logic can move
    them under ``.disconnected/`` without leaking the absolute path
    layout into the registry.

    ``start_route`` is the existing per-provider OAuth route that the
    Connect / Reconnect button links to. ``None`` means this is an
    api_key-only integration with no OAuth handshake.

    ``category`` is the human-readable group the dashboard renders this
    row under (e.g. "Identity & login", "Sales & CRM"). Category order
    on the page comes from CATEGORY_ORDER; within a category, rows
    render in their REGISTRY (slug) order.

    ``icon`` is the bare filename stem under ``neo/web/static/icons/``
    (without the ``.svg`` extension) for the brand logo. Multiple
    integrations can share a stem (the three Google identities all use
    ``google``). When the file is missing the template falls back to a
    colored initial bubble.
    """

    slug: str
    display_name: str
    kind: str  # "oauth", "api_key", "service_account"
    # REQUIRED (identity/gating model). Declares WHOSE identity this
    # integration acts under — the choke point (connections.credentials_for)
    # dispatches on it:
    #   "personal" — the credential IS a specific human's identity (their
    #                mailbox, their Slack user token, their logged-in browser
    #                session). Neo-for-X may use ONLY X's own credential from
    #                X's per-user vault; a missing credential means a
    #                CONNECT_CARD for X, NEVER another person's token.
    #   "org"      — one org-level credential (service account, app install,
    #                api key, brand account) behind the existing sharing
    #                policy (personal/approve/org; guests always denied).
    #                Every use is ATTRIBUTED (connection_use_log) and an org
    #                app never sends AS a specific human.
    #   "split"    — has both legs: a per-person personal credential is
    #                preferred; the org credential is the fallback under
    #                org-mode rules (e.g. ms_graph: your delegated mailbox
    #                vs. the echo@/admin app credential).
    # Declared as a defaulted field (dataclass ordering), but REQUIRED in
    # practice: _validate_identity_modes() raises at import if any REGISTRY
    # entry leaves it unset, and the scaffolder refuses specs without it.
    #
    # WHY SO MANY ROWS ARE "split". The super admin: "every single one of
    # these should be basically individualized." The rows marked
    # INDIVIDUALIZED below moved org -> split rather than org -> personal on
    # purpose: split prefers the requester's OWN credential and still falls
    # through to the shared one, so the flip changes no behaviour for an org
    # that has connected nothing per-person, and individualizes each person
    # the moment they connect themselves. Going straight to "personal" would
    # have cut off every team that has only the shared key -- a migration
    # disguised as a config change.
    identity_mode: str = ""
    # multi_account: this provider can hold SEVERAL accounts for ONE person
    # (their work Google and their personal Google; two people's accounts
    # on one site). Without it, a second account needed a second SHIPPED ROW
    # in code every deployment installs. The account is a
    # third key on the credential path -- connections.token_path(user, slug,
    # account=...) -- not a new slug.
    multi_account: bool = False
    # deprecated: this row still exists only because a live credential points
    # at it. The string says what replaced it and how to migrate. A
    # deprecated row is NOT removed in the same change that replaces it --
    # deleting a slug with a live token is a breaking change for every
    # deployment holding one (see tools/migrate_account.py).
    deprecated: str | None = None
    # superseded_by: the MACHINE-READABLE half of ``deprecated`` --
    # (new_slug, account) this row's credential should move to. The
    # migration tool reads this rather than parsing the prose, so the two
    # can never drift. None on a row that is deprecated with no replacement.
    superseded_by: tuple[str, str] | None = None
    # per_user_only (belt for personal-mode): when True, the credential file
    # NEVER resolves to the legacy flat creds-dir path — not even for the
    # primary user. Every person's token lives in users/<email>/<token_file>.
    # Used by "slack": the shared flat slack_user_token.json is read-never.
    per_user_only: bool = False
    category: str = "Other"
    icon: str = ""
    token_file: str | None = None
    flag_file: str | None = None
    oauth_client_file: str | None = None
    start_route: str | None = None
    # api-key validation: (api_key) -> (ok: bool, message: str)
    validate_fn: Callable[[str], tuple[bool, str]] | None = None
    # tuple of action slugs available: "connect" | "refresh" | "disconnect"
    # | "rotate_key" | "pause" | "enable"
    actions: tuple[str, ...] = ()
    # ``mailbox_status`` is the operator-set framing for accounts whose
    # original scope is dead but whose token bytes are still load-bearing
    # for a different scope. Currently used for google_primary: Gmail +
    # Calendar scopes died with a past mail migration, but the
    # Drive scope is still in use during the SharePoint port.
    #   - None | "live"          → normal card, all actions shown
    #   - "legacy_drive_only"    → no Refresh; suppress last_refresh_error
    #                              banner (the 401 spam is expected); a
    #                              ``note`` is surfaced as a subtitle.
    mailbox_status: str | None = None
    # Free-text subtitle for the card. Rendered under display_name when
    # set; lets a registry entry explain *why* it's in a non-standard
    # configuration without the operator having to read source.
    note: str | None = None
    # ``auto_refresh`` marks integrations whose RUNTIME client refreshes the
    # access token on use (e.g. a client with 10-minute tokens,
    # ms_graph via GraphClient). For these, a stamped access token past its
    # expiry is NOT a problem — the client mints a fresh one on the next call —
    # so ``status_for`` reports them "connected" as long as a refresh_token is
    # on file and the last refresh didn't error. Without this they flap to
    # "expired/disconnected" on the dashboard every few minutes.
    auto_refresh: bool = False
    # WHAT CAPABILITIES THIS ACCOUNT PROVIDES (the super admin: "we need a
    # mail interface that apps like Microsoft and Google connect to"). Tokens
    # are "<capability>:<protocol>" — capability and protocol together, so a
    # row cannot claim it provides mail without saying how it speaks, and an
    # unknown protocol is ignored rather than trusted. The platform interface
    # (neo/domain/mail.py) discovers providers by ASKING for this, which is why
    # it needs no edit when these rows become org_apps records.
    provides: tuple[str, ...] = ()
    # Self-onboarding help for api_key connections: where to get the key and a
    # link to that page. Surfaced on the card so connecting is self-serve.
    key_help: str | None = None
    key_url: str | None = None
    # NEW-ORG SETUP RECIPE (setup wizard): how a super-admin stands
    # this integration up for a fresh org. Keys:
    #   steps            tuple[str, ...] — numbered provider-console steps
    #   console_url      str — where the provider console lives
    #   credential_file  str|None — the creds-dir file the wizard may WRITE
    #                    (None = env/terminal-only, wizard shows steps only)
    #   credential_keys  tuple[str, ...] — fields the paste form collects
    #   manifest         bool — True when a rendered app manifest is offered
    #                    (a shipped template; see neo/domain/app_setup.py)
    setup: dict | None = None
    # --- declarative connection data -------------------------
    # These let a RUNTIME app record describe how to reach and verify a
    # service without shipping a Python wrapper for it. Built-ins may set them
    # too, but built-ins mostly carry a validate_fn instead.
    #
    #   api_base_url      https origin + optional prefix
    #   validate_endpoint path appended for the "is this key real" probe;
    #                     absent => probe the base, reject only on 401/403
    #   auth_header_style how the key becomes a header (see _AUTH_HEADER_STYLES)
    #   api_docs          human link surfaced in the UI; never fetched
    #   revoke            how to end the sign-in at the service on Disconnect
    #                     (neo/core/vendor_revoke.py); revoke_fn(blob) -> bool
    #                     where data cannot say it
    #   login_url         browser_session: page a streamed sign-in opens
    #   warm_url          browser_session: signed-in page used to re-check
    #
    # WHY validated data and not a route or a callable: a runtime record is
    # written by whoever asked Neo for the app, so every value here is
    # attacker-controlled input. org_apps.validate_spec is the wall.
    api_base_url: str | None = None
    validate_endpoint: str | None = None
    auth_header_style: str | None = None
    api_docs: str | None = None
    revoke: dict | None = None
    revoke_fn: Callable[[dict], bool] | None = None
    # own_address: every customer runs this service at an address of their own,
    # so there is no api_base_url to declare. The person types it beside the
    # key; it is saved as "base_url" in the token file.
    own_address: bool = False
    login_url: str | None = None
    warm_url: str | None = None
    # Declarative behaviour, evaluated by app_rules. Data, never code.
    rules: dict | None = None
    # A record's org_apps.record_stamp, when this row was read. None for a row
    # that is not from a record.
    registration: tuple[str, int] | None = None

    # Resolved paths -----------------------------------------------------

    @property
    def token_path(self) -> Path | None:
        return creds_dir() / self.token_file if self.token_file else None

    @property
    def flag_path(self) -> Path | None:
        return creds_dir() / self.flag_file if self.flag_file else None

    @property
    def oauth_client_path(self) -> Path | None:
        return (
            creds_dir() / self.oauth_client_file
            if self.oauth_client_file else None
        )


# ---------------------------------------------------------------------------
# Status computation
# ---------------------------------------------------------------------------


def _now() -> int:
    return int(time.time())


def _read_json(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def _identity_for(integration: Integration, token: dict[str, Any] | None) -> str | None:
    """Best-effort identity (email / username / "(api key)") from token blob."""
    if integration.kind in ("api_key",):
        return "(api key)"
    if integration.kind == "service_account":
        if not token:
            return None
        return token.get("client_email") or "(service account)"
    if not token:
        return None
    for key in ("email", "account", "user_email", "preferred_username", "upn"):
        v = token.get(key)
        if v:
            return v
    # OIDC id_token AND Microsoft access tokens carry the identity in their
    # JWT payload (MS access tokens have upn/preferred_username). Decode either.
    for jwt_field in ("id_token", "access_token"):
        jwt_val = token.get(jwt_field)
        if isinstance(jwt_val, str) and jwt_val.count(".") == 2:
            try:
                payload_b64 = jwt_val.split(".")[1]
                payload_b64 += "=" * (-len(payload_b64) % 4)
                payload = json.loads(base64.urlsafe_b64decode(payload_b64))
                for key in ("email", "preferred_username", "upn", "unique_name"):
                    if payload.get(key):
                        return payload[key]
            except Exception:
                pass
    return None


def _scopes_for(token: dict[str, Any] | None) -> list[str]:
    if not token:
        return []
    raw = token.get("scope") or token.get("scopes") or ""
    if isinstance(raw, list):
        return [str(s) for s in raw if s]
    if isinstance(raw, str):
        return [s for s in raw.split() if s]
    return []


# Scopes a SIGN-IN asks for: who you are, nothing you can be served with.
_LOGIN_ONLY_SCOPES = frozenset({
    "openid", "email", "profile",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
})


def is_login_only_token(token: dict[str, Any] | None) -> bool:
    """True for a token that proves identity and grants no data access.

    Signing in to Neo with Google yields exactly this: openid/email/profile,
    no refresh token, dead in an hour. It used to land in a non-primary
    user's google_primary slot and read as "Google: Connected" while it could
    not open one email. A sign-in is not a connection.
    """
    if not token or token.get("refresh_token"):
        return False
    scopes = _scopes_for(token)
    return bool(scopes) and all(sc in _LOGIN_ONLY_SCOPES for sc in scopes)


# Scopes that let Neo READ a Gmail mailbox. compose alone drafts but cannot
# read, so it does not count.
_GMAIL_READ_SCOPES = frozenset({
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://mail.google.com/",
})

# Where "Connect Gmail" goes for a Google sign-in that granted nothing: the
# per-user connect, narrowed to mail. google_primary's own start_route is the
# Neo SIGN-IN, which would only mint another login-only token.
GOOGLE_CONNECT_GMAIL_ROUTE = "/auth/google/connect/google_personal?scopes=gmail"


def can_read_mail(token: dict[str, Any] | None) -> bool:
    """True when this token's granted scopes include a Gmail READ scope."""
    return any(sc in _GMAIL_READ_SCOPES for sc in _scopes_for(token))


def refresh_health(token: dict[str, Any] | None) -> str | None:
    """REFRESH health of an OAuth token, the thing that decides whether it
    works. An access token is minted for an hour, so
    its ``expires_at`` is in the past almost always and says nothing; a row
    read "Connected" and "Expired Dec 19" at once.

      ok               -- a refresh token, and the last refresh did not fail
      failing          -- the last refresh attempt recorded an error
      no_refresh_token -- nothing to refresh with: dies when the access token does
      None             -- no token at all
    """
    if not token:
        return None
    if token.get("last_refresh_error"):
        return "failing"
    if not token.get("refresh_token"):
        return "no_refresh_token"
    return "ok"


_REFRESH_LABELS = {
    "ok": "Refresh OK",
    "failing": "Refresh failing",
    "no_refresh_token": "No refresh token",
}


def _account_rows(integration: Integration, user: str | None) -> list[dict[str, Any]]:
    """ONE row per connected address of a multi-account row (a person's two
    Google accounts), each with its own health and mail access. Best-effort:
    a listing failure is an empty list, never a broken dashboard."""
    if not integration.multi_account or not integration.token_file:
        return []
    out: list[dict[str, Any]] = []
    try:
        listed = _connections().list_accounts(user, integration.slug)
    except Exception:  # noqa: BLE001
        log.debug("status_for: list_accounts(%s) failed", integration.slug,
                  exc_info=True)
        return []
    for a in listed:
        tok = _read_json(a.get("path"))
        if not tok or is_login_only_token(tok):
            continue
        health = refresh_health(tok)
        out.append({
            "account": a.get("account"),
            "address": _identity_for(integration, tok) or a.get("label"),
            "is_default": bool(a.get("is_default")),
            "scopes": _scopes_for(tok),
            "can_read_mail": can_read_mail(tok),
            "refresh_health": health,
            "refresh_label": _REFRESH_LABELS.get(health or "", ""),
            "last_refresh_error": tok.get("last_refresh_error"),
        })
    return out


def status_for(integration: Integration, user: str | None = None) -> dict[str, Any]:
    """Compute the status payload the dashboard renders for one row.

    ``user`` (canonical email) scopes the connection to that user's namespace;
    the primary user (and None) resolve to the legacy flat files, so existing
    single-tenant behavior is unchanged. Never returns the token/api_key value.
    """
    connections = _connections()
    token_p = connections.token_path(user, integration.slug) if integration.token_file else None
    flag_p = connections.flag_path(user, integration.slug)
    token = _read_json(token_p)
    flag_present = bool(flag_p and flag_p.exists())
    token_present = token is not None
    # A runtime browser_session record (org_apps, kind="browser_session")
    # files token_file "<slug>_token.json" by convention, but a sign-in
    # captured in the streamed / on-device browser lands in
    # "<slug>_browser_cookies.json" (social_browser._write_session_blob) beside
    # it. Reading only token_file left every such app Disconnected forever,
    # even right after Neo announced "has been reconnected". Existence only: the blob's values are never read.
    session_name: str | None = None
    if integration.kind == "browser_session" and not token_present and token_p is not None:
        session_p = token_p.parent / f"{integration.slug}_browser_cookies.json"
        if session_p.exists():
            token_present = True
            session_name = session_p.name
    expires_at = None
    issued_at = None
    if token:
        expires_at = token.get("expires_at") or None
        issued_at = token.get("issued_at") or None

    # Classification rules per the ticket's definition:
    #   connected = token present + (no expiry OR expires_at > now) + flag-if-required
    #   expired   = token present but expires_at <= now AND no refresh token
    #               OR last refresh marked an error
    #   disconnected = no token, OR flag required but missing
    last_refresh_error = token.get("last_refresh_error") if token else None
    has_refresh_token = bool(token and token.get("refresh_token"))
    requires_flag = integration.flag_file is not None
    flag_ok = (not requires_flag) or flag_present
    # Card-manifest self-authorization, generalized: a token the
    # SECRET-CARD writer created is human-provisioned by definition — the
    # human typed the key into the card in their authenticated browser. The
    # runtime wrappers already honor the manifest (metabase, easypost); the
    # dashboard must agree, or a card-provisioned integration renders
    # Disconnected forever despite working (the super admin hit this on EasyPost).
    if requires_flag and not flag_present and token_present and integration.token_file:
        try:
            from neo.core.secret_write import _card_wrote  # noqa: WPS433
            # A captured browser session is human-provisioned the same way
            # (the person signed in themselves); the capture records the
            # session file's own name in the manifest.
            if _card_wrote(session_name or integration.token_file):
                flag_ok = True
        except Exception:  # noqa: BLE001 — manifest is best-effort
            pass

    # Legacy-mailbox framing: when the registry has explicitly marked
    # this row as drive-only-after-M365, the 401 noise from the dead
    # Gmail/Calendar scopes is expected and not actionable. Drop the
    # last_refresh_error so the red banner doesn't render, and keep the
    # status as "connected" (the Drive scope still works).
    is_legacy = integration.mailbox_status == "legacy_drive_only"
    if is_legacy:
        last_refresh_error = None

    # An oauth row whose org-level client config was never provisioned
    # (e.g. no Connected App credentials saved yet) can't actually start a
    # flow — /auth/<slug>/start would 503 into an admin-only instructional
    # page. The dashboard needs this BEFORE deciding whether "Connect" is a
    # real affordance, not just a dead end for whoever clicks it.
    oauth_client_configured = (
        integration.oauth_client_path is None
        or integration.oauth_client_path.exists()
    )
    note = integration.note
    # BLOCKED, as a first-class fact. "disconnected" is a state
    # the VIEWER can act on; an unprovisioned org client is one they cannot,
    # and rendering the same live Connect button for both is what produced a
    # button that could only ever 503. These two fields name the wall and who
    # is on the other side of it, so the UI can offer a fork (another method,
    # or a request to the person who can fix it) instead of a dead end.
    blocked_reason: str | None = None
    who_can_fix: str | None = None
    if not oauth_client_configured:
        blocked_reason = (
            f"{integration.display_name} needs a connected app set up for "
            "your workspace. That hasn't been done yet."
        )
        who_can_fix = "super_admin"
        if not note:
            note = (
                "Not set up yet — needs a super admin to finish the "
                f"connected-app setup. Ask {_brand()} in a message for another way in "
                "if one exists."
            )

    if not token_present:
        status = "disconnected"
    elif is_login_only_token(token):
        # A Neo sign-in's identity token, not a data grant (see above).
        status = "disconnected"
    elif not flag_ok:
        # Token bytes exist but the gate is closed (no flag AND no card-
        # manifest entry) — surface as disconnected so Enable is reachable.
        status = "disconnected"
    elif last_refresh_error:
        status = "expired"
    elif expires_at and int(expires_at) <= _now() and not has_refresh_token:
        status = "expired"
    elif (
        expires_at and int(expires_at) <= _now() and has_refresh_token
        and integration.auto_refresh
    ):
        # Short-lived token whose runtime client auto-refreshes (e.g.
        # ms_graph). A past-expiry stamp is normal here — the next API call
        # mints a fresh token — so report connected. A genuine failure would
        # have set last_refresh_error above and been caught as "expired".
        status = "connected" if flag_ok else "disconnected"
    elif expires_at and int(expires_at) <= _now() and has_refresh_token:
        # OAuth with refresh_token + expired access token: still actionable
        # via Refresh, but surface as expired so the super admin knows to act.
        status = "expired"
    else:
        status = "connected" if flag_ok else "disconnected"

    # A Neo SIGN-IN's identity token is not a connection: say so by name and
    # offer the one action that fixes it.
    signed_in_only = bool(token_present and is_login_only_token(token))
    status_label = None
    connect_action = None
    if signed_in_only:
        status_label = "Signed in only"
        if integration.slug.startswith("google"):
            connect_action = {"label": "Connect Gmail",
                              "href": GOOGLE_CONNECT_GMAIL_ROUTE}
    # last_refresh_error, not token's: a legacy row has its expected 401
    # noise dropped above and must not read "Refresh failing" either.
    health = (refresh_health(dict(token, last_refresh_error=last_refresh_error))
              if integration.kind == "oauth" and token else None)
    if signed_in_only:
        health = None
    disconnect_note = None
    if token_present and "disconnect" in integration.actions:
        from neo.core import vendor_revoke  # noqa: WPS433
        disconnect_note = vendor_revoke.before(integration)

    return {
        "slug": integration.slug,
        "display_name": integration.display_name,
        "kind": integration.kind,
        "identity_mode": integration.identity_mode,
        "status": status,
        "identity": _identity_for(integration, token),
        # A sign-in-only row has no refresh token, so its access-token
        # expiry is not health -- show none.
        "expires_at": (int(expires_at) if expires_at and not signed_in_only
                       else None),
        "issued_at": int(issued_at) if issued_at else None,
        "scopes": _scopes_for(token),
        "flag_present": flag_present,
        "flag_required": requires_flag,
        "token_present": token_present,
        "has_refresh_token": has_refresh_token,
        "last_refresh_error": last_refresh_error,
        "actions": list(integration.actions),
        "disconnect_note": disconnect_note,
        "kind": integration.kind,
        "start_route": integration.start_route,
        "mailbox_status": integration.mailbox_status,
        "note": note,
        "oauth_client_configured": oauth_client_configured,
        "blocked_reason": blocked_reason,
        "who_can_fix": who_can_fix,
        "key_help": integration.key_help,
        "key_url": integration.key_url,
        "needs_address": integration.own_address,
        "key_for": _key_for(integration) if integration.kind == "api_key" else None,
        "address": (str((token or {}).get("base_url") or "") or None
                    if integration.own_address else None),
        "signed_in_only": signed_in_only,
        "status_label": status_label,
        "connect_action": connect_action,
        "refresh_health": health,
        "refresh_label": _REFRESH_LABELS.get(health or "", None),
        "can_read_mail": can_read_mail(token) if token_present else False,
        "accounts": _account_rows(integration, user),
    }


# ---------------------------------------------------------------------------
# Action: disconnect (move-aside, NOT delete)
# ---------------------------------------------------------------------------


def _user_token_path(integration: Integration, user: str | None) -> Path | None:
    """Resolve ``user``'s token path for this integration via connections.

    Primary/None → legacy flat path (byte-identical to ``integration.token_path``).
    Other users → per-user namespace.
    """
    if integration.token_file is None:
        return None
    connections = _connections()
    return connections.token_path(user, integration.slug)


def _user_flag_path(integration: Integration, user: str | None) -> Path | None:
    """Resolve ``user``'s flag path for this integration via connections."""
    if integration.flag_file is None:
        return None
    connections = _connections()
    return connections.flag_path(user, integration.slug)


OWNER_NOTE = ".owner"


def is_persons_own(integration: Integration) -> bool:
    """Is the MAIN OWNER's copy of this (it lies in the shared folder) their
    own sign-in, or something the organization runs on?

    A "split" row that is a key was typed in for everybody; one that is a
    sign-in is the mailbox or account of whoever signed in."""
    mode = (integration.identity_mode or "personal").strip().lower()
    return mode == "personal" or (
        mode == "split" and integration.kind not in ("api_key", "service_account"))


def set_aside(path: Path, name: str, owner: str) -> Path:
    """Move ``path`` into ``.disconnected/`` as ``name``, with a note of whose
    it is, so deleting that person's account finds it."""
    sidecar = disconnected_dir()
    sidecar.mkdir(parents=True, exist_ok=True)
    target, n = sidecar / name, 1
    while target.exists():      # twice within one second: keep both
        target, n = sidecar / f"{name}.{n}", n + 1
    if owner:      # first: a move without its note would never be found again
        note = target.with_name(target.name + OWNER_NOTE)
        note.write_text(owner)
        os.chmod(note, 0o600)
    shutil.move(str(path), str(target))
    return target


def _aside_owner(integration: Integration, user: str | None, path: Path) -> str:
    conns = _connections()
    who = conns.canonical_user(email=user) or conns._primary()
    if path.parent == creds_dir() and not is_persons_own(integration):
        return ""      # the organization's, whoever pressed the button
    return who or ""


def remove_set_aside(people: list[str]) -> int:
    """Remove for good what these addresses disconnected. Returns how many
    sign-ins went.

    What was set aside before the note existed is removed only when the
    sign-in itself says it is one of these addresses. The rest names nobody
    and might be a colleague's or the organization's, so it stays."""
    me = {p.strip().lower() for p in people if p}
    found = set_aside_of(me)
    for f in found:
        f.unlink(missing_ok=True)
        f.with_name(f.name + OWNER_NOTE).unlink(missing_ok=True)
    return sum(1 for f in found if ".flag" not in f.name)


def set_aside_of(people) -> list[Path]:
    me = {p.strip().lower() for p in people if p}
    d = disconnected_dir()
    if not me or d.is_symlink() or not d.is_dir():
        return []
    files = sorted(f for f in d.iterdir() if f.is_file() and not f.is_symlink())
    out, rows = [], None
    for f in files:
        if f.name.endswith(OWNER_NOTE):
            continue
        note = f.with_name(f.name + OWNER_NOTE)
        if note.exists():
            if note.read_text().strip().lower() in me:
                out.append(f)
            continue
        if ".disconnected." not in f.name:
            continue
        if rows is None:
            rows = [i for i in all_integrations() if i.token_file and is_persons_own(i)]
        left, stamp = f.name.rsplit(".disconnected.", 1)
        for i in rows:
            if left != i.token_file and not left.startswith(i.token_file + "."):
                continue
            if str(_identity_for(i, _read_json(f)) or "").strip().lower() in me:
                out.append(f)
                if i.flag_file:
                    flag = d / f"{i.flag_file}{left[len(i.token_file):]}.disconnected.{stamp}"
                    if flag.is_file() and not flag.with_name(flag.name + OWNER_NOTE).exists():
                        out.append(flag)
                break
    return list(dict.fromkeys(out))


def disconnect(
    integration: Integration,
    *,
    user: str | None = None,
    now_fn: Callable[[], int] = _now,
    account: str | None = None,
) -> dict[str, Any]:
    """Move the token + flag files into ``.disconnected/`` with a timestamp,
    then end the access at the service (neo/core/vendor_revoke.py).

    Kept for DISCONNECTED_KEEP_DAYS, then ``purge_disconnected`` deletes them.
    Returns ``moved`` (server paths: never for a page), and ``vendor``, what
    the service said (``state``, ``message``, ``link``), or None when there was
    no sign-in to end.

    ``user`` (canonical email) scopes which namespace's files are moved;
    primary/None resolves to the legacy flat paths so single-tenant
    behavior is unchanged.
    """
    moved = []
    gone: list[Path] = []
    sidecar = disconnected_dir()
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(now_fn()))
    paths = _disconnect_paths(integration, user, account)
    held = []
    for path, tag in paths:
        if path and path.exists():
            if path.name == integration.token_file:
                held.append(_read_json(path) or {})
            # The account rides in the sidecar name: a default slot and a
            # named slot share a filename, and one would overwrite the other.
            target = set_aside(path, f"{path.name}{tag}.disconnected.{stamp}",
                               _aside_owner(integration, user, path))
            moved.append(str(target))
            gone.append(path)
    if integration.multi_account and moved:
        _repoint_default_after_disconnect(integration, user)
    running: list[str] = []
    if moved:
        from neo.domain import app_service  # noqa: WPS433
        running = app_service.credentials_withdrawn(gone)
    from neo.core import vendor_revoke  # noqa: WPS433
    return {"moved": moved, "sidecar_dir": str(sidecar),
            "still_running": running, "vendor": vendor_revoke.end_access(integration, held) if held else None}


def still_running_note(result: dict[str, Any]) -> str:
    """For the person who disconnected. Not which apps: they may be someone else's."""
    return (". An app that uses it could not be restarted and may still have the old "
            "key: ask an admin (Neo's log says more)") if result.get("still_running") else ""


def disconnect_answer(integration: Integration, result: dict[str, Any]) -> dict[str, Any]:
    """What the person is told, the same on every surface: message, level, link."""
    name = integration.display_name
    if not result.get("moved"):
        return {"message": f"{name}: already disconnected", "level": "ok", "link": None}
    v = result.get("vendor") or {"state": "ended", "message": "Disconnected.", "link": None}
    said = v["message"][0].lower() + v["message"][1:]
    held_on = still_running_note(result)
    said = said.rstrip(".") + held_on if held_on else said
    return {"message": f"{name}: {said}", "link": v["link"],
            "level": "err" if held_on or v["state"] == "failed" else "ok"}


DISCONNECTED_KEEP_DAYS = 30
_STAMPED = re.compile(r"\.disconnected\.(\d{8}T\d{6})$")


def purge_disconnected(now: float | None = None) -> int:
    """Delete the copies ``disconnect`` kept, once they are 30 days old. How
    many went. A file without a time in its name counts from when it was put
    there."""
    before = (time.time() if now is None else now) - DISCONNECTED_KEEP_DAYS * 86400
    gone = 0
    try:
        kept = list(os.scandir(disconnected_dir()))
    except FileNotFoundError:
        return 0
    for f in kept:
        try:
            if f.is_dir(follow_symlinks=False):
                continue
            st, m = f.stat(follow_symlinks=False), _STAMPED.search(f.name)
            since = calendar.timegm(time.strptime(m[1], "%Y%m%dT%H%M%S")) if m else max(st.st_mtime, st.st_ctime)
            if since < before:
                os.unlink(f.path)
                gone += 1
        except (OSError, ValueError) as e:
            log.warning("purge_disconnected: a kept copy stays (%s)", type(e).__name__)
    return gone


def _disconnect_paths(
    integration: Integration, user: str | None, account: str | None,
) -> list[tuple[Path | None, str]]:
    """Every (file, sidecar tag) a disconnect moves.

    No ``account``: the default slot, exactly as before -- plus, for a
    multi-account row, the named slot holding the SAME address, so the
    address really goes away rather than surviving as a twin. An
    ``account``: that named slot, plus the default slot when it holds that
    same address."""
    default_tok = _user_token_path(integration, user)
    default_flag = _user_flag_path(integration, user)
    if not integration.multi_account:
        return [(default_tok, ""), (default_flag, "")]
    conns = _connections()
    default_addr = ((_read_json(default_tok) or {}).get("account") or "").strip().lower()
    want = (account or "").strip().lower() or default_addr
    out: list[tuple[Path | None, str]] = []
    if not account or (default_addr and default_addr == want):
        out += [(default_tok, ""), (default_flag, "")]
    if want:
        try:
            tag = "." + conns.safe_account(want)
            out += [(conns.token_path(user, integration.slug, account=want), tag),
                    (conns.flag_path(user, integration.slug, account=want), tag)]
        except ValueError:
            pass
    return out


def _repoint_default_after_disconnect(integration: Integration, user: str | None) -> None:
    """After a multi-account disconnect, keep the person working: if the
    default slot is now empty and another address is still connected, point
    the default at it (credentials_for follows the pointer). Best-effort."""
    try:
        conns = _connections()
        if (conns.token_path(user, integration.slug)).exists():
            return
        rest = [a for a in conns.list_accounts(user, integration.slug) if a.get("account")]
        conns.set_default_account(user, integration.slug,
                                  rest[0]["account"] if rest else None)
    except Exception:  # noqa: BLE001
        log.debug("disconnect: default repoint failed for %s", integration.slug,
                  exc_info=True)


# ---------------------------------------------------------------------------
# Action: pause/enable (flag toggle without touching token bytes)
# ---------------------------------------------------------------------------


def _key_files(integration: Integration, user: str | None) -> list[Path]:
    """Every file a service app could be running on through this connection."""
    keys = {p for p in (_user_token_path(integration, user),) if p}
    if integration.multi_account:
        flags = {_user_flag_path(integration, user)}
        with contextlib.suppress(Exception):
            flags |= {_connections().flag_path(user, integration.slug, account=a["account"])
                      for a in _connections().list_accounts(user, integration.slug)
                      if a.get("account")}
        keys |= {p for p, _ in _disconnect_paths(integration, user, None)
                 if p and p not in flags}
    keys |= {p.parent / f"{integration.slug}_browser_cookies.json" for p in list(keys)
             if (integration.kind or "") == "browser_session"}
    return sorted(keys)


def pause(integration: Integration, user: str | None = None) -> dict[str, Any]:
    """Also takes the key from the service apps that run on it. ``still_running``:
    those that may still have it."""
    from neo.domain import app_service_keys  # noqa: WPS433
    p, keys, unsure = _user_flag_path(integration, user), _key_files(integration, user), []
    try:
        app_service_keys.mark_paused(keys, p)
    except OSError:
        log.warning("integrations_pause: %s: service apps may keep the key",
                    integration.slug, exc_info=True)
        unsure = ["?"]
    if p and p.exists():
        p.unlink()
    return {"still_running": unsure or app_service_keys.changed(integration.slug, keys)}


def enable(integration: Integration, user: str | None = None) -> None:
    """ValueError, with nothing changed, when the app was deleted since
    ``integration`` was read: the next app of its name would be switched on."""
    with _same_app(integration, ValueError):
        _write_flag(integration, user)
    _switched_on(integration, user)


def _switched_on(integration: Integration, user: str | None) -> None:
    """Service apps get back a key that was paused. Never raises: it is on already."""
    from neo.domain import app_service_keys  # noqa: WPS433
    try:
        keys = _key_files(integration, user)
        app_service_keys.clear_paused(keys)
        app_service_keys.changed(integration.slug, keys)
    except Exception:  # noqa: BLE001
        log.warning("integrations_enable: %s: service apps were not told",
                    integration.slug, exc_info=True)


def _write_flag(integration: Integration, user: str | None) -> None:
    p = _user_flag_path(integration, user)
    if p is None:
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    p.touch()
    try:
        os.chmod(p, 0o640)
    except OSError:
        pass
    if shutil.which("setfacl"):
        try:
            subprocess.run(
                ["setfacl", "-m", f"u:{ACL_READ_USER}:r", str(p)],
                check=False, capture_output=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            pass


# ---------------------------------------------------------------------------
# Action: OAuth refresh (token-rotation against the provider)
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _same_app(integration: Integration, refuse: type[Exception], *, tries: int = 1):
    """For a credential saved after asking the provider: ``refuse`` when the app
    was deleted since ``integration`` was read, or its next owner would get it.
    A row Neo ships without a record cannot be deleted."""
    if integration.registration is None:
        yield
        return
    from neo.domain import org_apps  # noqa: WPS433
    try:
        with org_apps.still_registered(integration.slug, integration.registration,
                                       tries=tries):
            yield
    except ValueError as e:
        raise refuse(f"{e}. Nothing was saved.") from e
    except sqlite3.Error as e:
        raise refuse("Neo's database was busy, so nothing was saved. "
                     "Try again in a minute, and reconnect if that is refused.") from e


def _atomic_write_token(path: Path, blob: dict[str, Any]) -> None:
    """Same contract as ms_graph._save_token: temp+fsync+rename+chmod+ACL."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(blob, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    try:
        os.chmod(path, 0o640)
    except OSError:
        pass
    if shutil.which("setfacl"):
        try:
            subprocess.run(
                ["setfacl", "-m", f"u:{ACL_READ_USER}:r", str(path)],
                check=False, capture_output=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            pass


def _http_post_form(
    url: str, form: dict[str, str], *, headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    """POST x-www-form-urlencoded, return (status, body). Monkeypatched by tests."""
    req = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(form).encode(),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            **(headers or {}),
        },
        method="POST",
    )
    try:
        with net_reach.urlopen(req, timeout=20) as resp:
            return resp.getcode(), resp.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


# urllib's default User-Agent is "Python-urllib/3.x", and Cloudflare bans that
# signature outright: the request never reaches the provider, it comes back as
# a 403 whose body is "error code: 1010". A validator reading that 403 as "the
# provider refused this key" then throws away a VALID key. Drata is behind
# exactly that edge (the super admin's good key was rejected; the same URL and
# key via curl returned a clean 401 JSON from Drata itself). Any honest UA gets
# through, so send one on every validator probe.
_PROBE_UA = "Neo/1.0"

# Cloudflare's own edge-block bodies, as opposed to a provider's auth refusal.
_EDGE_BLOCK_RE = re.compile(r"error code:\s*\d{4}", re.I)


def _is_edge_block(status: int, body: str) -> bool:
    """True when a 4xx came from a CDN/WAF in front of the API, not the API.

    A Cloudflare block is a bare "error code: NNNN" with no provider JSON. It
    says nothing about whether the key is good, so callers must not read it as
    a rejection.
    """
    if status not in (401, 403):
        return False
    text = (body or "").strip()
    return bool(text) and len(text) < 200 and bool(_EDGE_BLOCK_RE.search(text))


def _http_get_with_auth(url: str, headers: dict[str, str]) -> tuple[int, str]:
    """GET with custom headers. Monkeypatched by tests."""
    from neo.core import public_http  # noqa: WPS433
    headers = {"User-Agent": _PROBE_UA, **headers}
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with public_http.open_same_host(req, timeout=20) as resp:
            return resp.getcode(), resp.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


class RefreshError(RuntimeError):
    """Raised when a token refresh attempt fails. Message is safe to show."""


def refresh_oauth_token(
    integration: Integration, user: str | None = None,
) -> dict[str, Any]:
    """Exchange the stored refresh_token for a new access_token + persist.

    Returns the updated status dict. Raises ``RefreshError`` with a
    message suitable for inline display when refresh fails.

    ``user`` (canonical email) scopes which namespace's token is refreshed;
    primary/None resolves to the legacy flat path so single-tenant behavior
    is unchanged.

    Provider-specific token endpoints:
      google_primary, google_gmail_compose, any seeded google_* row
        → https://oauth2.googleapis.com/token (Authlib also accepts that)
      ms_graph
        → https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token
    """
    if integration.kind != "oauth":
        raise RefreshError(f"{integration.slug} is not an OAuth integration")
    token_path = _user_token_path(integration, user)
    if token_path is None or not token_path.exists():
        raise RefreshError("not connected yet — connect first")
    from neo.domain import app_auth  # noqa: WPS433
    rec = app_auth.oauth_record(integration.slug)
    if rec is not None and app_auth.refresh_enabled(rec.get("oauth")):
        # A RECORD that opted in to refresh: its token_url and field map
        # live on the record, so the generic record engine refreshes it
        # under the same lock. (Built-in rows have no record: unchanged.)
        blob, state = app_auth.force_refresh(integration.slug, token_path)
        if state == "refreshed_unsaved":
            raise RefreshError(f"{integration.display_name} was renewed, but the new "
                               "sign-in could not be saved on this server")
        if state != "refreshed":
            reason = (blob or {}).get(app_auth.ERROR_KEY) if blob else None
            if state == "reconnect_needed":
                try:
                    reason = json.loads(token_path.read_text()).get(
                        app_auth.ERROR_KEY)
                except (OSError, ValueError):
                    reason = None
            raise RefreshError(
                f"{integration.display_name} refresh failed ({state})"
                + (f": {reason}" if reason else " — reconnect it"))
        return status_for(integration, user)
    # Serialize with any runtime refresher (an app's own client) via the
    # same flock convention (<token_file>.lock). Providers that rotate
    # refresh tokens (Ory) revoke the whole grant chain when a
    # consumed refresh token is replayed, so the token MUST be (re)read
    # inside the lock — never refreshed from a stale copy.
    lock_fh = None
    try:
        lock_fh = open(token_path.with_name(token_path.name + ".lock"), "a")
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
    except OSError:
        if lock_fh is not None:
            lock_fh.close()
        lock_fh = None
    try:
        return _refresh_oauth_token_locked(integration, user, token_path)
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lock_fh.close()


def _refresh_oauth_token_locked(
    integration: Integration, user: str | None, token_path: Path,
) -> dict[str, Any]:
    try:
        token = json.loads(token_path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise RefreshError(f"Token file unreadable: {e}") from e
    refresh_token = token.get("refresh_token")
    if not refresh_token:
        raise RefreshError(
            "No refresh_token on file — reconnect to re-grant offline_access"
        )

    slug = integration.slug
    if slug.startswith("google_"):
        endpoint, form = _google_refresh_form(integration, token, refresh_token)
        headers: dict[str, str] = {}
    elif slug == "ms_graph":
        endpoint, form = _ms_graph_refresh_form(integration, token, refresh_token)
        headers = {}
    elif slug == "notion":
        endpoint, form, headers = _notion_refresh_form(
            integration, token, refresh_token,
        )
    else:
        # GENERIC: standard OAuth 2.0 refresh_token grant. Not a fallback so
        # much as the actual protocol — Notion's own handler comment above
        # calls it "the OAuth 2.0 standard refresh-token grant", and the only
        # way the hand-written forms differ is WHERE the client
        # credentials go: in the form body (Google, MS) or a Basic header
        # (Notion). That is RFC 6749's client_secret_post vs
        # client_secret_basic, i.e. one implementation and a two-value flag.
        #
        # The ones above are kept as-is rather than migrated: each has quirks
        # worth not disturbing (Google reads client id/secret from the token
        # blob first), and they are
        # covered by their own tests. This branch is what lets a RUNTIME app
        # record refresh at all — previously any slug without a hand-written
        # handler simply could not, which is why kind="oauth" had to be
        # refused for records.
        endpoint, form, headers = _generic_refresh_form(
            integration, token, refresh_token,
        )

    status, body = _http_post_form(endpoint, form, headers=headers)
    if status != 200:
        # Persist the error on the token so /integrations renders the
        # provider's actual rejection message rather than just "expired".
        # (Status code + first 200 chars — never echo back the refresh
        # token; the provider's body wouldn't include it but the cap is
        # defense-in-depth against unexpected reflections.)
        snippet = body[:200] if body else f"HTTP {status}"
        try:
            token["last_refresh_error"] = snippet
            with _same_app(integration, RefreshError):
                _atomic_write_token(token_path, token)
        except OSError:
            pass
        except RefreshError as e:
            if not isinstance(e.__cause__, sqlite3.Error):  # busy: say what was refused
                raise
        raise RefreshError(f"Provider returned HTTP {status}: {snippet}")

    try:
        fresh = json.loads(body)
    except json.JSONDecodeError as e:
        raise RefreshError(f"Provider returned non-JSON: {e}") from e

    now = _now()
    persist = dict(token)
    persist["access_token"] = fresh.get("access_token") or persist.get("access_token")
    if fresh.get("refresh_token"):
        persist["refresh_token"] = fresh["refresh_token"]
    expires_in = int(fresh.get("expires_in", 3600))
    persist["expires_at"] = now + expires_in
    persist["issued_at"] = now
    if fresh.get("scope"):
        persist["scope"] = fresh["scope"]
    if fresh.get("token_type"):
        persist["token_type"] = fresh["token_type"]
    persist.pop("last_refresh_error", None)
    # The provider may have ended the old token, so this one is not given up soon.
    with _same_app(integration, RefreshError, tries=3):
        _atomic_write_token(token_path, persist)
    log.info(
        "integrations_refresh ok slug=%s expires_at=%d",
        slug, persist["expires_at"],
    )
    return status_for(integration, user)


def _generic_refresh_form(
    integration: Integration, token: dict[str, Any], refresh_token: str,
) -> tuple[str, dict[str, str], dict[str, str]]:
    """The standard OAuth 2.0 refresh grant (RFC 6749 §6).

    Everything comes from data — the token blob or the record — so no per
    provider code is needed:

      token_endpoint      token blob, then the record's oauth client file
      client id/secret    same two places
      client auth style   "basic" -> Authorization: Basic base64(id:secret)
                          anything else -> credentials in the form body

    Raises RefreshError with something actionable when a required value is
    missing, because "refresh failed" with no reason is what sends someone
    reading source.
    """
    cfg = _read_json(integration.oauth_client_path) or {}
    endpoint = (
        token.get("token_uri")
        or token.get("token_endpoint")
        or cfg.get("token_endpoint")
        or ""
    ).strip()
    if not endpoint:
        raise RefreshError(
            f"{integration.slug} has no token endpoint — add "
            '"token_endpoint" to its OAuth client config, then reconnect.'
        )
    client_id = (token.get("client_id") or cfg.get("client_id") or "").strip()
    client_secret = (
        token.get("client_secret") or cfg.get("client_secret") or ""
    ).strip()
    if not client_id:
        raise RefreshError(
            f"{integration.slug} has no client id — an admin sets that up in "
            "Workspace setup before anyone can connect."
        )

    form = {"grant_type": "refresh_token", "refresh_token": refresh_token}
    headers: dict[str, str] = {}
    style = (token.get("client_auth") or cfg.get("client_auth") or "").lower()
    if style == "basic":
        headers["Authorization"] = "Basic " + base64.b64encode(
            f"{client_id}:{client_secret}".encode()
        ).decode()
    else:
        form["client_id"] = client_id
        if client_secret:
            form["client_secret"] = client_secret
    return endpoint, form, headers


def _google_refresh_form(
    integration: Integration, token: dict[str, Any], refresh_token: str,
) -> tuple[str, dict[str, str]]:
    """The Google provider's refresh (neo.core.conn_providers.google):
    issuing client in the token, then the org's sign-in app (settings, then
    GOOGLE_CLIENT_ID/SECRET env), then the row's client file."""
    from neo.core import conn_providers as _cp
    tok = dict(token)
    tok["refresh_token"] = refresh_token
    return _cp.provider_refresh(
        "google", tok, _read_json(integration.oauth_client_path) or {})


def _ms_graph_refresh_form(
    integration: Integration, token: dict[str, Any], refresh_token: str,
) -> tuple[str, dict[str, str]]:
    """The Microsoft provider's refresh (neo.core.conn_providers.microsoft):
    the token's own tenant + issuing client, then the org's sign-in app; the
    secret from ms_app_secret (vault first), omitted when there is none."""
    from neo.core import conn_providers as _cp
    tok = dict(token)
    tok["refresh_token"] = refresh_token
    return _cp.provider_refresh("microsoft", tok, {})


def _notion_refresh_form(
    integration: Integration, token: dict[str, Any], refresh_token: str,
) -> tuple[str, dict[str, str], dict[str, str]]:
    """Notion's token endpoint takes Basic auth + an x-www-form-urlencoded
    body in the OAuth 2.0 standard refresh-token grant. (The initial
    authorization_code exchange uses JSON, but refresh accepts form data
    too — and keeping it as form here lets us reuse _http_post_form.)"""
    cfg = _read_json(integration.oauth_client_path) or {}
    endpoint = own_address(cfg.get("token_endpoint"), "https://api.notion.com/v1/oauth/token",
                           "notion.com", RefreshError)
    auth = base64.b64encode(
        f"{cfg.get('client_id','')}:{cfg.get('client_secret','')}".encode()
    ).decode()
    form = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }
    headers = {"Authorization": f"Basic {auth}"}
    return endpoint, form, headers


# ---------------------------------------------------------------------------
# Action: api-key rotate (validate against provider, then write)
# ---------------------------------------------------------------------------


class KeyRotationError(RuntimeError):
    """Raised when validation fails — message is the provider's error."""


def _key_for(integration: Integration) -> str | None:
    """Names what a key typed for this app is for: whose app, for whom, at which
    address. The key form carries it, so a form left open cannot send the key to
    an address that came later. None for a row in code, which cannot change."""
    if integration.registration is None:
        return None
    what = [integration.slug, integration.registration, integration.api_base_url or "",
            str(integration.own_address or ""), integration.identity_mode or ""]
    return hashlib.sha256(json.dumps(what).encode()).hexdigest()[:32]


def _require_approved_record(integration: Integration) -> None:
    """A key is pasted for the app a person approved, not for one a task rewrote."""
    if integration.registration is None:
        return
    from neo.domain import org_apps  # noqa: WPS433
    try:
        org_apps.require_approved(integration.slug, "record")
    except org_apps.Unapproved as e:
        raise KeyRotationError(f"{e}. Nothing was saved.") from e


def _probe_url(base: str | None, endpoint: str | None) -> str:
    end = (endpoint or "").strip()
    return (base or "").strip().rstrip("/") + ("/" + end.lstrip("/") if end else "")


def key_address(spec: dict[str, Any]) -> str:
    """Where a key typed for this app record is sent, written so that a
    look-alike letter or a name in front of an "@" can't pass for another
    address. With the path: on some hosts anyone can have a page."""
    parts = urllib.parse.urlsplit(_probe_url(spec["api_base_url"], spec.get("validate_endpoint")))
    host = parts.hostname or ""
    try:
        host = host.encode("idna").decode()
    except UnicodeError:
        host = host.encode("ascii", "backslashreplace").decode()
    port = f":{parts.port}" if parts.port else ""
    return f"{host}{port}{urllib.parse.quote(parts.path, safe='/%')}"


def rotate_api_key(
    integration: Integration, new_key: str, user: str | None = None,
    address: str | None = None, *, key_for: str | None = None,
) -> dict[str, Any]:
    """Validate the new key with the provider, then persist.

    ``address`` is the person's own server, for an app with ``own_address``.
    Left out, the address already saved is used. ``key_for`` is what the form
    was opened for (_key_for); a page from before it existed sends none.

    On failure, the existing token file is left untouched.

    ``user`` (canonical email) scopes which namespace's key is written;
    primary/None resolves to the legacy flat path so single-tenant behavior
    is unchanged.
    """
    if integration.kind != "api_key":
        raise KeyRotationError(
            f"{integration.slug} is not an api-key integration"
        )
    if not new_key or not new_key.strip():
        raise KeyRotationError("Empty key — paste a value first")
    if key_for and key_for != _key_for(integration):
        raise KeyRotationError("This app's settings changed since you opened this form. Nothing "
                               "was sent. Reload the page and check where the key goes")
    _require_approved_record(integration)
    token_path = _user_token_path(integration, user)
    own = _own_address(integration, address, _read_json(token_path) if token_path else None)
    # An app whose key check is more than one GET keeps it in its own plugin.
    from neo.core import app_plugins
    validator = (integration.validate_fn
                 or app_plugins.hook(integration.slug, "validate_key")
                 or _row_validator(integration, own))
    if validator is None:
        # Actionable, not a dead end. The old message ("No validator
        # registered") told the user nothing they could act on and was
        # guaranteed for every runtime app record.
        raise KeyRotationError(
            f"{integration.slug} can't verify a key yet — add an API address "
            "(api_base_url) to the app so the key can be checked before it's "
            "saved."
        )
    ok, msg = validator(new_key.strip())
    if not ok:
        raise KeyRotationError(msg)

    if token_path is None:
        raise KeyRotationError(f"{integration.slug} has no token_file configured")
    flag_path = _user_flag_path(integration, user)
    switched_on = False
    with _same_app(integration, KeyRotationError):
        if integration.registration is not None:
            from neo.domain import org_apps  # noqa: WPS433
            _require_approved_record(integration)
            now = org_apps.get_spec(integration.slug) or {}
            if any((now.get(f) or None) != (getattr(integration, f) or None)
                   for f in ("api_base_url", "own_address", "identity_mode")):
                raise KeyRotationError("The app's settings changed while the key was "
                                       "being checked. Nothing was saved.")
        existing = _read_json(token_path) or {}
        existing["api_key"] = new_key.strip()
        existing["issued_at"] = _now()
        existing.pop("last_refresh_error", None)
        if own is not None:
            existing["base_url"], existing["public_address"] = own
        _atomic_write_token(token_path, existing)
        # Re-enable the flag if it had one.
        if flag_path and not flag_path.exists():
            _write_flag(integration, user)
            switched_on = True
    if switched_on:
        _switched_on(integration, user)
    log.info("integrations_rotate ok slug=%s", integration.slug)
    return status_for(integration, user)


# ---------------------------------------------------------------------------
# Generic, record-driven api-key validation
# ---------------------------------------------------------------------------
#
# WHY: `rotate_api_key` used to hard-require a `validate_fn`, which only a
# hand-written registry row can carry. A RUNTIME app record therefore rendered
# an "Add key" button that always failed with "No validator registered" — a
# visible control that could never work (owner decision). A record can now
# describe its own probe with data instead.
#
# The four styles below are not invented: they are exactly what the existing
# per-provider validators below do — raw (ClickUp), bearer (HubSpot, Brex),
# basic_key (Dropbox Sign), token (GitHub-style). One implementation, shared by
# validation AND by the client that later uses the key, so "verified" can never
# mean something different from "sent".


def auth_header_for(style: str | None, key: str) -> dict[str, str]:
    """The Authorization header for a key, by declared style.

    Unknown/absent style falls back to bearer — the overwhelmingly common
    shape. It cannot be arbitrary text: org_apps.validate_spec restricts the
    field to this set precisely so a record cannot inject a header.
    """
    k = (key or "").strip()
    st = (style or "bearer").strip().lower()
    if st == "raw":
        return {"Authorization": k}
    if st == "token":
        return {"Authorization": f"token {k}"}
    if st == "x_api_key":
        return {"X-API-Key": k}
    if st == "basic_key":
        # key as the username, empty password
        return {"Authorization": "Basic "
                + base64.b64encode(f"{k}:".encode()).decode()}
    return {"Authorization": f"Bearer {k}"}


def _own_address(integration: "Integration", typed: str | None,
                 saved: dict | None) -> tuple[str, bool] | None:
    """(address, public only) for an app each customer runs themselves; None
    for every other app.

    A typed address is a member's input that the server then calls, so it must
    be a public https name. One an administrator put in the token file on the
    server by hand is kept as it is, private network or not.
    """
    if not integration.own_address:
        return None
    text = (typed or "").strip().rstrip("/")
    before = str((saved or {}).get("base_url") or "").strip().rstrip("/")
    if not text or text == before:
        if not before:
            raise KeyRotationError(
                f"Add the web address of your {integration.display_name}, "
                "for example https://name.example.com")
        return before, bool((saved or {}).get("public_address"))
    from neo.domain.org_apps import _url_problem  # noqa: WPS433
    if "://" not in text:
        text = "https://" + text
    problem = _url_problem(text, "The address")
    parts = urllib.parse.urlsplit(text)
    if not problem and (parts.query or parts.fragment or "\\" in text):
        problem = "The address must be a plain web address"
    if problem:
        raise KeyRotationError(problem)
    return text, True


def _check_own_address(integration: "Integration", base: str, public: bool):
    """The key check for an address the person gave: 200 with JSON, or no."""
    url = base + "/" + (integration.validate_endpoint or "").lstrip("/")

    def _validate(key: str) -> tuple[bool, str]:
        headers = {"Accept": "application/json",
                   **auth_header_for(integration.auth_header_style, key)}
        try:
            if public:
                from neo.core import public_http  # noqa: WPS433
                status, raw = public_http.request(
                    "GET", url, {"User-Agent": _PROBE_UA, **headers})
                body = raw.decode(errors="replace")
            else:
                status, body = _http_get_with_auth(url, headers=headers)
        except (OSError, http.client.HTTPException) as e:
            why = getattr(e, "reason", None) or e
            return False, f"Neo couldn't reach {base}: {why}"
        if status in (401, 403):
            return False, f"{integration.display_name} refused this key"
        try:
            good = status == 200 and isinstance(json.loads(body), (dict, list))
        except ValueError:
            good = False
        # What the address answered is not repeated: it may be any website.
        return good, ("" if good else f"{base} does not answer like "
                      f"{integration.display_name} (HTTP {status}). Check the address.")

    return _validate


def _row_validator(integration: "Integration", own: tuple[str, bool] | None = None):
    """A validator derived from the record's own fields, or None.

    Two shapes, mirroring what the hand-written validators do:

    * `validate_endpoint` present -> GET base+endpoint, require 200. A real
      positive check.
    * `api_base_url` only -> GET the base and reject ONLY on 401/403. Anything
      else (404, 405, a redirect) means the host answered but that path isn't
      an API — which says nothing about the key, so don't fail the user for it.

    Returns None when the record has no api_base_url, so the caller can say
    something actionable instead of "no validator".
    """
    if own is not None:
        return _check_own_address(integration, *own) if integration.validate_endpoint else None
    base = (integration.api_base_url or "").strip()
    if not base:
        return None
    endpoint = (integration.validate_endpoint or "").strip()
    style = integration.auth_header_style
    url = _probe_url(integration.api_base_url, integration.validate_endpoint)
    # Belt to validate_spec's braces: never let a joined path leave the host
    # the record declared, even if a record were written by raw SQL.
    if not url.startswith(base.rstrip("/")):
        return None

    def _validate(key: str) -> tuple[bool, str]:
        status, body = _http_get_with_auth(url, headers=auth_header_for(style, key))
        # A CDN in front of the API blocked the probe; it never saw the key, so
        # store it rather than rejecting on someone else's 403.
        if _is_edge_block(status, body):
            return (True, "stored (the provider's CDN blocked the check, "
                          "key not verified)")
        if endpoint:
            return (status == 200, _safe_error(status, body))
        if status in (401, 403):
            return (False, _safe_error(status, body))
        return (True, "")

    return _validate


# ---------------------------------------------------------------------------
# Per-provider api-key validators
# ---------------------------------------------------------------------------


def _validate_clickup(key: str) -> tuple[bool, str]:
    status, body = _http_get_with_auth(
        "https://api.clickup.com/api/v2/user",
        headers={"Authorization": key},
    )
    return (status == 200, _safe_error(status, body))


def check_key(url: str, style: str, key: str) -> tuple[bool, str]:
    """For a plugin's ``validate_key`` hook: the key is good only when ``url``
    answers 200 to it."""
    status, body = _http_get_with_auth(url, headers=auth_header_for(style, key))
    return (status == 200, _safe_error(status, body))


def _safe_error(status: int, body: str) -> str:
    """Trim long provider bodies; never echo the key."""
    if status == 200:
        return "ok"
    snippet = (body or "").strip().splitlines()[:3]
    return f"HTTP {status}: {' '.join(snippet)[:240]}"


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


# Category render order on the dashboard. The integrations within each
# category render in REGISTRY order. Any integration with a category not
# listed here falls into the trailing "Other" bucket so a registry entry
# without an explicit category still appears on the page.
CATEGORY_ORDER: tuple[str, ...] = (
    "Identity & login",
    "Microsoft 365",
    "Meetings",
    "Sales & CRM",
    "Finance",
    "Productivity",
    "Security & Compliance",
    "Commerce",
    "Marketing & Social",
    "Developer tools",
    "Travel",
    # EasyPost (shipping labels) landed with category="Operations" but was
    # never added here, so it sorted after every ordered category and the
    # dashboard's group order stopped matching CATEGORY_ORDER.
    "Operations",
    "Other",
)


# Cancelling one Google token cancels all that Google gave this server's app for
# that account, whichever row it was given to.
_GOOGLE_REVOKE = {"url": "https://oauth2.googleapis.com/revoke", "whole_grant": True,
                  "manage_url": "https://myaccount.google.com/connections"}


def _end_github_installation(blob: dict) -> bool:
    from neo.domain import github_app  # noqa: WPS433
    return github_app.end_installation(blob)


REGISTRY: list[Integration] = [
    Integration(
        # Only the Drive scope on this token is used; mail and calendar
        # come from the other mail connection. Surface as
        # legacy_drive_only so the card stops showing a red 401 banner
        # + Refresh-now button that's guaranteed to fail. Slug stays
        # ``google_primary`` to preserve runner-side identity routing.
        slug="google_primary",
        identity_mode="personal",
        display_name="Google Drive (older sign-in)",
        kind="oauth",
        category="Identity & login",
        icon="google-drive",
        token_file="oauth_tokens.json",
        flag_file=None,  # always-on, no per-identity flag
        oauth_client_file="oauth_client.json",
        start_route="/auth/google/login",
        # No "refresh" — refreshing the dead Gmail/Calendar scopes will
        # 401 forever. Disconnect stays so the super admin can retire the row if
        # the SharePoint port finishes.
        revoke=_GOOGLE_REVOKE,
        actions=("disconnect",),
        mailbox_status="legacy_drive_only",
        note="Only the Drive access of this sign-in is used.",
    ),
    Integration(
        slug="google_personal",
        identity_mode="personal",
        # The connector DECLARES what it provides, so
        # the platform's mail + calendar interfaces (neo/domain/mail.py,
        # calendars.py) serve a member's own Google with no Google branch in
        # any route. identity_mode "personal" sorts it after work accounts,
        # so it is never a person's default when they also have M365; pick
        # it with ?account=google_personal.
        provides=("mail:gmail", "calendar:google_calendar"),
        # ONE GOOGLE PERIMETER. A person's work Google and their
        # personal Google are two ACCOUNTS of one connection, not two
        # products -- so they are two accounts on THIS row rather than two
        # shipped slugs. That is what google_primary / google_gmail_compose /
        # a per-person Google slot were: one human's three logins, each needing
        # its own row because the credential path had no account key.
        multi_account=True,
        # per_user_only: the credential NEVER resolves to a flat shared file,
        # not even for the primary user. Every person's Google lands in
        # users/<email>/google_personal_token.json. Without this the primary
        # would read a flat path nothing ever writes, and two teammates
        # connecting would race for one slot. Same belt as the "slack" row.
        per_user_only=True,
        display_name="Google (your account)",
        kind="oauth",
        category="Identity & login",
        icon="google",
        token_file="google_personal_token.json",
        flag_file="google_personal_enabled.flag",
        oauth_client_file="oauth_client.json",
        # The PER-USER connect flow (neo/web/routes/auth.py,
        # GOOGLE_CONNECT_TARGETS["google_personal"]). The four rows around
        # this one are the super admin's org-level Google slots; this is the row any
        # teammate connects for themselves. Append ?scopes=gmail,calendar
        # to narrow the ask from the default full menu.
        start_route="/auth/google/connect/google_personal",
        revoke=_GOOGLE_REVOKE,
        actions=("connect", "refresh", "pause", "enable", "disconnect"),
        auto_refresh=True,  # slug starts with google_ → Google refresh form
        note="Your own Google account — Gmail, Calendar, Drive and contacts. "
             "The assistant uses YOUR token for YOUR tasks; it is not shared with "
             "anyone else unless you share it.",
    ),
    Integration(
        slug="google_gmail_compose",
        identity_mode="personal",
        display_name="Google (gmail compose fallback)",
        kind="oauth",
        category="Identity & login",
        icon="gmail",
        token_file="oauth_tokens_gmail.json",
        flag_file=None,
        oauth_client_file="oauth_client.json",
        start_route="/auth/google/login",
        revoke=_GOOGLE_REVOKE,
        actions=("connect", "refresh", "disconnect"),
    ),
    Integration(
        slug="google_drive_sa",
        identity_mode="org",
        display_name="Google Drive (service account)",
        kind="service_account",
        category="Identity & login",
        icon="google-drive",
        token_file="gdrive-sa.json",
        flag_file=None,
        actions=("disconnect",),
    ),
    Integration(
        slug="ms_graph",
        provides=("mail:microsoft_graph", "calendar:microsoft_graph"),
        identity_mode="split",
        display_name="Microsoft Graph",
        kind="oauth",
        category="Microsoft 365",
        icon="microsoft",
        token_file="ms_graph_token.json",
        flag_file="ms_graph_enabled.flag",
        oauth_client_file="m365_oauth_client.json",
        start_route="/auth/microsoft/login",
        # Microsoft lets no app end one person's sign-in; they remove it there.
        revoke={"manage_url": "https://myapps.microsoft.com/"},
        actions=("connect", "refresh", "pause", "enable", "disconnect"),
        auto_refresh=True,  # GraphClient refreshes on 401 / near expiry
        setup={
            "console_url": "https://portal.azure.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade",
            "manifest": False,
            "credential_file": None,  # env-based: wizard never writes .env
            "credential_keys": (),
            "steps": (
                "Azure Portal → App registrations → New registration. "
                "Supported account types: this org only. Redirect URI (Web): "
                "<your-echo-origin>/auth/microsoft/callback.",
                "API permissions → Microsoft Graph → Delegated: openid, "
                "profile, email, offline_access, Mail.ReadWrite, Mail.Send, "
                "Calendars.ReadWrite, Files.ReadWrite.All — then grant admin "
                "consent.",
                "Certificates & secrets → New client secret.",
                "Terminal step: set MICROSOFT_CLIENT_ID, "
                "MICROSOFT_CLIENT_SECRET, MICROSOFT_TENANT_ID in "
                "the instance env file (the wizard never writes .env), "
                "restart the web app (neo-web), then sign in via /auth/microsoft/login.",
            ),
        },
    ),
    Integration(
        slug="clickup",
        # INDIVIDUALIZED: everyone on the team has their own
        # ClickUp account (owner decision).
        identity_mode="split",
        display_name="ClickUp",
        kind="api_key",
        category="Productivity",
        icon="clickup",
        token_file="clickup_token.json",
        flag_file="clickup_enabled.flag",
        validate_fn=_validate_clickup,
        actions=("rotate_key", "pause", "enable", "disconnect"),
        key_help="In ClickUp: avatar → Settings → Apps → Generate / copy your "
                 "personal API token (starts with pk_).",
        key_url="https://app.clickup.com/settings/apps",
    ),
    Integration(
        slug="salesforce",
        # INDIVIDUALIZED: each person connects their own account. A deal touched as the wrong user is wrong data.
        identity_mode="split",
        display_name="Salesforce",
        kind="oauth",
        category="Sales & CRM",
        icon="salesforce",
        token_file="salesforce_token.json",
        flag_file="salesforce_enabled.flag",
        oauth_client_file="salesforce_oauth_client.json",
        start_route="/auth/salesforce/start",
        revoke={"url": "https://login.salesforce.com/services/oauth2/revoke",
                "base_field": "instance_url"},
        actions=("connect", "disconnect"),
        setup={
            "console_url": "https://login.salesforce.com",
            "manifest": False,
            "credential_file": "salesforce_oauth_client.json",
            # login_base is OPTIONAL and last: an org on a My Domain
            # (acme.my.salesforce.com) must authorize against ITS host, not
            # login.salesforce.com. app_plugins/salesforce/connect.py has always
            # read cfg["login_base"] — previously, nothing could ever
            # WRITE it, because the generic oauth validator dropped every
            # key but client_id/client_secret/redirect_uri. Leave it blank
            # for an org still on the shared login host.
            "credential_keys": (
                "client_id", "client_secret", "redirect_uri", "login_base",
            ),
            "steps": (
                # The scopes here MUST match app_plugins/salesforce/connect.py's
                # DEFAULT_SCOPES. They said "offline_access" while the flow
                # requests "id", and Salesforce rejects an authorize call
                # whose scope the Connected App doesn't carry — so the very
                # first Connect after a by-the-book setup died on
                # invalid_scope.
                "Salesforce Setup → App Manager → New Connected App; enable "
                "OAuth, selected scopes: api, refresh_token, id (\"Manage "
                "user data via APIs\", \"Perform requests at any time\", "
                "\"Access the identity URL service\").",
                "Callback URL: <your-echo-origin>/auth/salesforce/callback.",
                "Paste the Consumer Key (client_id) + Consumer Secret below. "
                "If your org uses a My Domain, also paste it as login_base "
                "(e.g. https://acme.my.salesforce.com); leave it blank "
                "otherwise.",
                "Validate & Save, then Connect on this card. Note Salesforce "
                "can take ~10 minutes to publish a new Connected App.",
            ),
        },
    ),
    Integration(
        slug="notion",
        # INDIVIDUALIZED: everyone has their own Notion account
        # (owner decision).
        identity_mode="split",
        display_name="Notion",
        kind="oauth",
        category="Productivity",
        icon="notion",
        # token_file MUST be notion_oauth_token.json —
        # that's the path the OAuth callback at
        # neo/web/routes/notion.py writes. The legacy notion_token.json
        # was for a never-shipped Internal Integration Token path.
        # neo/domain/notion.py reads notion_oauth_token.json with
        # notion_token.json as a defensive fallback.
        token_file="notion_oauth_token.json",
        flag_file="notion_enabled.flag",
        oauth_client_file="notion_oauth_client.json",
        start_route="/auth/notion/start",
        # MUST include "connect" or the template's primary-action ladder
        # (Connect > Refresh > Rotate key) falls through to Refresh and
        # the disconnected card renders a Refresh button instead of
        # Connect. Notion OAuth tokens don't expire (per Notion docs as
        # of 2026), so Refresh has no real purpose — Connect / Disconnect
        # is the actual lifecycle, same shape as Salesforce.
        revoke={"url": "https://api.notion.com/v1/oauth/revoke", "auth": "basic", "body": "json",
                "token_fields": ["access_token"], "headers": {"Notion-Version": "2022-06-28"},
                "manage_url": "https://www.notion.so/my-integrations"},
        actions=("connect", "pause", "enable", "disconnect"),
        setup={
            "console_url": "https://www.notion.so/my-integrations",
            "manifest": False,
            "credential_file": "notion_oauth_client.json",
            "credential_keys": ("client_id", "client_secret", "redirect_uri"),
            "steps": (
                "notion.so/my-integrations → New integration → type Public.",
                "Redirect URI: <your-echo-origin>/auth/notion/callback.",
                "Copy the OAuth client ID + secret into the fields below, "
                "Validate & Save, then press Connect on this card.",
            ),
        },
    ),
    # "slack" (user-token OAuth) is no longer a committed row:
    # it is a kind="oauth" app RECORD shipped as data in
    # neo/domain/app_records/slack.json, seeded by neo.domain.app_seed and
    # served by the generic /auth/<slug> engine (neo/domain/app_auth.py).
    Integration(
        slug="github",
        identity_mode="org",
        display_name="GitHub",
        kind="oauth",
        category="Developer tools",
        icon="github",
        # The "token" here is installation METADATA, not a secret — the
        # broker (neo/domain/github_app.py) mints 1-hour installation
        # tokens on demand from the app private key, so there's nothing
        # long-lived to refresh or rotate. Connect bounces through
        # GitHub's own account/repo picker (read-only perms baked into
        # the org's GitHub App registration).
        token_file="github_app_installation.json",
        flag_file="github_enabled.flag",
        oauth_client_file="github_app_client.json",
        start_route="/auth/github/start",
        revoke_fn=_end_github_installation,
        revoke={"manage_url": "https://github.com/settings/installations"},
        actions=("connect", "pause", "enable", "disconnect"),
    ),
    Integration(
        slug="linkedin_browser",
        identity_mode="personal",
        display_name="LinkedIn (browser session)",
        kind="browser_session",
        category="Marketing & Social",
        icon="linkedin",
        # No usable API for pulling DOWN posts: org-page deletes need
        # LinkedIn's restricted Community Management API, and even approved it
        # can only delete posts the app itself created (not Buffer-authored
        # ones). So access is a logged-in browser session (Playwright
        # storage-state), captured once locally. Draft-first: deleting a live
        # post is gated behind explicit human approval (confirm=True).
        token_file="linkedin_browser_session.json",
        flag_file="linkedin_browser_enabled.flag",
        actions=("connect", "pause", "enable", "disconnect"),
        start_route="/browser-session/linkedin",
        note="Uses your own signed-in browser session (Playwright). Check the site's terms on automated use. "
             "Capture once locally: python3 -m neo.domain.social_browser capture linkedin",
    ),
    Integration(
        slug="facebook_browser",
        identity_mode="personal",
        display_name="Facebook (browser session)",
        kind="browser_session",
        category="Marketing & Social",
        icon="facebook",
        # Page-post comments/edits have no usable API path for us; access is a
        # logged-in browser session, same pattern as linkedin_browser. Distinct
        # from facebook_marketplace (separate session + purpose).
        token_file="facebook_browser_cookies.json",
        flag_file="facebook_browser_enabled.flag",
        actions=("connect", "pause", "enable", "disconnect"),
        start_route="/browser-session/facebook",
        note="Uses your own signed-in browser session (Playwright). Check the site's terms on automated use. "
             "Authorize at /browser-session/facebook.",
    ),
    Integration(
        slug="x_browser",
        identity_mode="personal",
        display_name="X / Twitter (browser session)",
        kind="browser_session",
        category="Marketing & Social",
        icon="twitter",
        # v2 delete endpoint needs a PAID developer tier (~$100/mo write
        # access). Browser session avoids that: drive the logged-in account
        # and delete tweets the same way a human would. Draft-first, gated.
        token_file="x_browser_session.json",
        flag_file="x_browser_enabled.flag",
        actions=("connect", "pause", "enable", "disconnect"),
        start_route="/browser-session/x",
        note="Logged-in browser session (Playwright), avoids the $100/mo X "
             "write API. Capture once locally: python3 -m neo.domain.social_browser capture x",
    ),
    Integration(
        slug="google_youtube",
        identity_mode="org",
        display_name="YouTube",
        kind="oauth",
        category="Marketing & Social",
        icon="youtube",
        # YouTube Data API v3 rides Google OAuth. slug starts with "google_" so
        # the refresh dispatch (refresh_oauth_token) picks up the Google refresh
        # form automatically. Connect is the secondary-Google-identity flow at
        # /auth/google/connect/google_youtube (requests the youtube.upload scope
        # with offline_access + consent); it persists the token here + flips the
        # flag. neo/domain/youtube.py reads this token and auto-refreshes on use.
        token_file="oauth_tokens_youtube.json",
        flag_file="google_youtube_enabled.flag",
        oauth_client_file="oauth_client.json",
        start_route="/auth/google/connect/google_youtube",
        revoke=_GOOGLE_REVOKE,
        actions=("connect", "refresh", "pause", "enable", "disconnect"),
        auto_refresh=True,  # youtube.py refreshes the access token on use
        note="Video upload workflow — Neo drafts a YouTube card, you Send to "
             "publish the MP4 to the channel.",
    ),
    Integration(
        slug="salesforce_browser",
        # INDIVIDUALIZED: the UI-only half of Salesforce. A
        # logged-in browser session IS one person's identity, so there is no
        # org leg to fall back to -- personal, not split.
        identity_mode="personal",
        display_name="Salesforce (browser session)",
        kind="browser_session",
        category="Sales & CRM",
        icon="salesforce",
        # The API integration above was scaffolded but never provisioned
        # (needs a Salesforce connected app + admin setup). This path rides
        # the desktop-bridge Chrome instead: sign in once via the streamed
        # /browser-session window (works from a phone), the session persists
        # in the bridge profile, and Neo drives the logged-in org over CDP.
        token_file="salesforce_browser_cookies.json",
        flag_file="salesforce_browser_enabled.flag",
        actions=("connect", "pause", "enable", "disconnect"),
        start_route="/browser-session/salesforce",
        note="Logged-in browser session via the desktop bridge / streamed "
             "window. Authorize at /browser-session/salesforce.",
    ),
    Integration(
        slug="google_admin",
        identity_mode="org",
        display_name="Google Workspace Admin",
        kind="oauth",
        category="Identity & login",
        icon="google",
        # Admin SDK Directory (READ-ONLY) + License Manager, consented by a
        # Workspace super-admin via the secondary-Google-identity connect flow
        # at /auth/google/connect/google_admin. Powers user/license
        # enumeration and license unassignment (offboarding) via the
        # flag-gated client in its app plugin. Directory writes
        # (suspend/delete) are deliberately NOT in scope.
        token_file="oauth_tokens_google_admin.json",
        flag_file="google_admin_enabled.flag",
        oauth_client_file="oauth_client.json",
        start_route="/auth/google/connect/google_admin",
        revoke=_GOOGLE_REVOKE,
        actions=("connect", "refresh", "pause", "enable", "disconnect"),
        auto_refresh=True,  # google_admin.py refreshes the access token on use
        note="Workspace user + license admin (directory read-only, license "
             "unassign). License removals are confirm-gated.",
    ),
    Integration(
        slug="airbnb_browser",
        identity_mode="personal",
        # Two people's logins are two ACCOUNTS, not two apps --
        # which is what a per-person Airbnb row (now an org_rows row) had to be
        # before the credential path had an account key.
        multi_account=True,
        display_name="Airbnb (browser session)",
        kind="browser_session",
        category="Travel",
        icon="airbnb",
        # Airbnb has no consumer API — access is a logged-in browser session
        # (same pattern as linkedin_browser/facebook_browser). Connect via the
        # streamed browser at /browser-session/airbnb: the traveler logs into
        # THEIR Airbnb account through the stream and the session cookies are
        # persisted server-side (values never logged). Read-only use by
        # default (trips/reservations/messages); any mutation is draft-first.
        token_file="airbnb_browser_cookies.json",
        flag_file="airbnb_browser_enabled.flag",
        actions=("connect", "pause", "enable", "disconnect"),
        start_route="/browser-session/airbnb",
        note="Logged-in browser session (Playwright). Authorize at "
             "/browser-session/airbnb — used to read trips & reservations.",
    ),
    Integration(
        slug="booking_browser",
        identity_mode="personal",
        display_name="Booking.com (browser session)",
        kind="browser_session",
        category="Travel",
        icon="booking",
        token_file="booking_browser_cookies.json",
        flag_file="booking_browser_enabled.flag",
        actions=("connect", "pause", "enable", "disconnect"),
        start_route="/browser-session/booking",
        note="Logged-in browser session (Playwright). Authorize at "
             "/browser-session/booking — used to read trips & reservations.",
    ),
    Integration(
        slug="hotels_browser",
        identity_mode="personal",
        display_name="Hotels.com (browser session)",
        kind="browser_session",
        category="Travel",
        icon="hotels",
        token_file="hotels_browser_cookies.json",
        flag_file="hotels_browser_enabled.flag",
        actions=("connect", "pause", "enable", "disconnect"),
        start_route="/browser-session/hotels",
        note="Logged-in browser session (Playwright). Authorize at "
             "/browser-session/hotels — used to read trips & reservations.",
    ),
]


VALID_IDENTITY_MODES = ("personal", "org", "split")


def _validate_identity_modes() -> None:
    """identity_mode is REQUIRED on every registry row (identity/
    gating model). Fail LOUDLY at import — a row without a declared mode
    would otherwise silently fail-closed to "personal" in the choke point,
    which is safe but hides a modeling omission from the operator."""
    bad = [
        i.slug for i in REGISTRY
        if (i.identity_mode or "").strip().lower() not in VALID_IDENTITY_MODES
    ]
    if bad:
        raise ValueError(
            "REGISTRY entries missing/invalid REQUIRED identity_mode "
            f"(personal|org|split): {', '.join(bad)}"
        )


def _validate_deprecations() -> None:
    """A deprecated row must say where its credential goes, and the target
    must exist and actually accept accounts. Checked at import so a future
    deprecation cannot ship as a dead end the migration tool can't follow."""
    by_slug = {i.slug: i for i in REGISTRY}
    for i in REGISTRY:
        if i.superseded_by is None:
            continue
        target, account = i.superseded_by
        dest = by_slug.get(target)
        if dest is None:
            raise ValueError(
                f"{i.slug} is superseded by unknown row {target!r}"
            )
        if not dest.multi_account:
            raise ValueError(
                f"{i.slug} is superseded by {target!r}, which is not "
                "multi_account -- it cannot hold a second account"
            )
        if not account:
            raise ValueError(f"{i.slug} names no account on {target!r}")
        if not i.deprecated:
            raise ValueError(
                f"{i.slug} has superseded_by but no human-readable "
                "`deprecated` note for the dashboard"
            )


def _append_org_rows() -> None:
    """Per-org rows (org_rows kind="integration") join the static registry.

    A row that exists only because one org has a live credential pointing at
    it (a deprecated, person-named slot awaiting migration) is DATA, not
    product code: every deployment ships without it and the org
    that needs it carries it in its seed bundle. A broken DB or a malformed
    row leaves the static list untouched."""
    try:
        from neo.core import org_rows
        rows = org_rows.list_rows("integration")
    except Exception:  # noqa: BLE001
        return
    from neo.core import app_plugins
    # A shipped record's slug is taken too: a row here would hide the record.
    known = {i.slug for i in REGISTRY} | set(app_plugins.shipped_slugs())
    for row in rows:
        kw = {k: v for k, v in row.items() if k not in ("key", "order")}
        kw.setdefault("slug", row["key"])
        if kw["slug"] in known:
            continue
        sup = kw.get("superseded_by")
        if sup:
            dest = next((i for i in REGISTRY if i.slug == sup[0]), None)
            if dest is None or not dest.multi_account or not kw.get("deprecated"):
                log.warning("org_rows integration %r skipped: bad superseded_by",
                            row.get("key"))
                continue
        for k in ("actions", "superseded_by", "provides"):
            if isinstance(kw.get(k), list):
                kw[k] = tuple(kw[k])
        try:
            REGISTRY.append(Integration(**kw))
            known.add(kw["slug"])
        except Exception as e:  # noqa: BLE001
            log.warning("org_rows integration %r skipped: %s", row.get("key"), e)


_append_org_rows()
_validate_identity_modes()
_validate_deprecations()


def all_integrations(viewer: str | None = None) -> list[Integration]:
    """Static REGISTRY + the runtime rows VISIBLE to ``viewer`` (org_apps).

    The runtime layer exists because which apps an ORG has is deployment
    data, not product code (owner decision), and apps are USER-owned with
    task/device-style sharing: default private, per-person
    shares, org-wide visibility. viewer=None = primary/legacy surfaces (all
    rows). Fail-open to just the static list: a broken DB must not take the
    dashboard down.
    """
    try:
        # Shipped app records (neo/domain/app_records) exist as rows before
        # anything lists them — once per database per process.
        from neo.domain import app_seed  # noqa: WPS433
        app_seed.ensure_once()
    except Exception:  # noqa: BLE001
        pass
    try:
        from neo.domain import org_apps  # noqa: WPS433

        return REGISTRY + org_apps.custom_integrations(viewer=viewer)
    except Exception:  # noqa: BLE001
        return list(REGISTRY)


def get_integration(slug: str, viewer: str | None = None) -> Integration | None:
    """Resolve a slug, optionally scoped to what ``viewer`` may see.

    Viewer defaults to None = UNSCOPED, deliberately. Two different callers
    need opposite things:

    * A REQUEST handler acting on a user's behalf must pass the viewer, or any
      signed-in person who guesses a private app's slug can address it
      (visibility was enforced only on the list surfaces).
    * ``connections`` internals (_legacy_filename, _flag_filename,
      _per_user_only, identity_mode) must resolve ANY slug regardless of who
      is asking. Making viewer mandatory would silently fail-close
      ``identity_mode`` to "personal" wherever a call site was missed — which
      would make org apps un-shareable with no error at all. That is a worse
      failure than the one being fixed, so the default stays unscoped and
      request paths opt in.
    """
    # A built-in is a built-in for everyone: answer it from the static list
    # without touching org_apps. Previously, resolving "metabase" or
    # "clickup" built the whole merged list (every runtime record, its
    # shares, its owners) to find a row that was first in it anyway — on
    # every credential resolution, from a dozen sweep threads at once.
    for i in REGISTRY:
        if i.slug == slug:
            return i
    for i in all_integrations(viewer=viewer):
        if i.slug == slug:
            return i
    # A SHIPPED record (neo/domain/app_records) the merged list didn't have:
    # not seeded on this box yet, or state.db unreadable in this process.
    try:
        from neo.domain import app_seed  # noqa: WPS433
        return app_seed.resolve_missing(slug, viewer=viewer)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# New-org setup wizard: recipes + the manifest YAML emitter
# ---------------------------------------------------------------------------

# A provider app MANIFEST is data shipped beside its app record —
# neo/domain/app_records/manifests/<slug>.json, rendered by
# neo/domain/app_setup.render_manifest (S2: the Slack-only
# SLACK_MANIFEST_* tables and slack_manifest() that used to live here moved
# into that template). The YAML emitter below is the generic half it uses.


def _yaml_dump(value: Any, indent: int = 0) -> str:
    """Tiny deterministic YAML emitter for the manifest structure (dicts,
    lists, strings, bools). No PyYAML dependency — the venvs don't ship it.
    Strings are always double-quoted with JSON escaping (valid YAML)."""
    pad = "  " * indent
    if isinstance(value, dict):
        lines = []
        for k, v in value.items():
            if isinstance(v, (dict, list)) and v:
                lines.append(f"{pad}{k}:")
                lines.append(_yaml_dump(v, indent + 1))
            else:
                lines.append(f"{pad}{k}: {_yaml_scalar(v)}")
        return "\n".join(lines)
    if isinstance(value, list):
        lines = []
        for v in value:
            if isinstance(v, (dict, list)) and v:
                lines.append(f"{pad}-")
                lines.append(_yaml_dump(v, indent + 1))
            else:
                lines.append(f"{pad}- {_yaml_scalar(v)}")
        return "\n".join(lines)
    return f"{pad}{_yaml_scalar(value)}"


def _yaml_scalar(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return "null"
    if isinstance(v, (int, float)):
        return str(v)
    return json.dumps(str(v))


def setup_recipe(integration: Integration) -> dict[str, Any] | None:
    """The wizard recipe for one integration: the explicit ``setup`` dict
    when declared, else an auto-generated one for api_key rows (their
    key_help/key_url + rotate-key flow already make them self-serve)."""
    if integration.setup:
        r = dict(integration.setup)
        r.setdefault("credential_file", None)
        r.setdefault("credential_keys", ())
        r.setdefault("manifest", False)
        return r
    if integration.kind == "api_key":
        steps = []
        if integration.key_help:
            steps.append(integration.key_help)
        steps.append(
            f"Paste the key via 'Add key' on the {integration.display_name} "
            "card below (validates against the provider, then saves)."
        )
        return {
            "console_url": integration.key_url,
            "manifest": False,
            "credential_file": None,  # rotate-key flow owns the write
            "credential_keys": (),
            "steps": tuple(steps),
        }
    return None


def list_status(user: str | None = None) -> list[dict[str, Any]]:
    """Render the dashboard table — one status dict per registry row,
    scoped to ``user``'s connection namespace (primary/None = legacy)."""
    return [status_for(i, user) for i in all_integrations(viewer=user)]


def list_groups(user: str | None = None) -> dict[str, Any]:
    """Render the dashboard payload grouped by category.

    Returns a dict with:
      - ``rows``: flat list (back-compat with the original list_status output)
      - ``groups``: ordered list of {title, rows, total, connected, needs_refresh, disconnected}
      - ``summary``: global counts {total, connected, needs_refresh, disconnected}

    ``needs_refresh`` here is the ticket's user-facing label for the
    ``expired`` internal status — every row whose token is past expiry
    surfaces as "needs refresh" in the per-category and global summaries.
    """
    rows = list_status(user)

    by_cat: dict[str, list[dict[str, Any]]] = {}
    for integ, row in zip(all_integrations(viewer=user), rows):
        # Augment the row with the registry's category + icon so the
        # template can render the card without re-reading REGISTRY.
        row = dict(row)
        row["category"] = integ.category
        row["icon"] = integ.icon
        by_cat.setdefault(integ.category, []).append(row)

    # Preserve CATEGORY_ORDER; trailing categories (if any registry entry
    # had a category outside the order tuple) are appended in insertion order.
    ordered: list[str] = []
    for cat in CATEGORY_ORDER:
        if cat in by_cat:
            ordered.append(cat)
    for cat in by_cat:
        if cat not in ordered:
            ordered.append(cat)

    groups = []
    for cat in ordered:
        cat_rows = by_cat[cat]
        groups.append({
            "title": cat,
            "rows": cat_rows,
            "total": len(cat_rows),
            "connected": sum(1 for r in cat_rows if r["status"] == "connected"),
            "needs_refresh": sum(1 for r in cat_rows if r["status"] == "expired"),
            "disconnected": sum(1 for r in cat_rows if r["status"] == "disconnected"),
        })

    flat_rows = [r for g in groups for r in g["rows"]]
    summary = {
        "total": len(flat_rows),
        "connected": sum(1 for r in flat_rows if r["status"] == "connected"),
        "needs_refresh": sum(1 for r in flat_rows if r["status"] == "expired"),
        "disconnected": sum(1 for r in flat_rows if r["status"] == "disconnected"),
    }
    return {"rows": rows, "groups": groups, "summary": summary}
