"""OAuth login / callback / logout endpoints.

Flow:
  GET /              → if not signed in, render login.html (provider picks).
                       If signed in, redirect to /tasks.
  GET /login         → same as / but explicit.
  GET /auth/{provider}/login    → Authlib authorize_redirect → provider.
  GET /auth/{provider}/callback → exchange code → validate email against
                                  VULCAN_ALLOWED_EMAILS → set session, or
                                  render 403 with the rejected email.
  POST /logout       → clear session, redirect to /login.
  GET  /logout       → same (some browsers prefer GET for "sign out" links).
"""
from __future__ import annotations

import asyncio

import html
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from ..auth import is_email_allowed, is_email_allowed_multi, provider_configured

from ..flags import multi_user_enabled
from neo.core import paths as _neo_paths  # instance layout (creds dir)
from .. import org_settings as _org_settings
from .. import connect_confirm as _connect_confirm
from .. import native_auth as _native_auth
from .. import identity_link as _identity_link
from .. import oauth_state as _oauth_state
from ..oauth_finish_page import render_finish_page
import collections.abc as _abc

log = logging.getLogger("neo.web.auth")


def _signin(provider: str):
    """(OrgApp, secret) of the app that MINTED a token we are about to
    persist: the refresh must redeem against that same client
    (routed through conn_providers; env-only installs unchanged)."""
    from neo.core import conn_providers as cp
    return cp.signin_app(provider), cp.signin_secret(provider)

router = APIRouter()


# Where the Microsoft Graph delegated token is persisted after a successful
# /auth/microsoft/callback. The Slack channel's GraphClient reads from this path with
# the flag-gated pattern every token file uses. We override only via
# tests (MS_GRAPH_TOKEN_PATH env var).
MS_GRAPH_TOKEN_PATH_DEFAULT = _neo_paths.creds_dir_at_import() / "ms_graph_token.json"
MS_GRAPH_FLAG_PATH_DEFAULT = _neo_paths.creds_dir_at_import() / "ms_graph_enabled.flag"
# Service user that needs read access to the rotated token (like every
# token file).
from neo.core.vault_acl import TURN_ACCOUNT as _MS_GRAPH_ACL_READ_USER  # the turn account that reads tokens


def _ms_graph_token_path() -> Path:
    return Path(
        os.environ.get("MS_GRAPH_TOKEN_PATH", str(MS_GRAPH_TOKEN_PATH_DEFAULT))
    )


def _ms_graph_flag_path() -> Path:
    return Path(
        os.environ.get("MS_GRAPH_FLAG_PATH", str(MS_GRAPH_FLAG_PATH_DEFAULT))
    )


# Second MS Graph identity: a privileged admin account whose delegated token
# carries directory-admin roles. Logging in as one of these emails (org
# setting m365_admin_emails) routes the token to a SEPARATE slot so it doesn't
# overwrite the primary user's everyday token. Provisioning (create user / license) uses this one;
# everything else stays on the default identity.
MS_GRAPH_ADMIN_TOKEN_PATH_DEFAULT = _neo_paths.creds_dir_at_import() / "ms_graph_admin_token.json"
MS_GRAPH_ADMIN_FLAG_PATH_DEFAULT = _neo_paths.creds_dir_at_import() / "ms_graph_admin_enabled.flag"


def _ms_graph_admin_emails() -> set[str]:
    raw = os.environ.get("MS_GRAPH_ADMIN_EMAILS")
    if raw is None:
        return {e.lower() for e in _org_settings.csv("m365_admin_emails")}
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


def _ms_graph_admin_token_path() -> Path:
    return Path(
        os.environ.get(
            "MS_GRAPH_ADMIN_TOKEN_PATH", str(MS_GRAPH_ADMIN_TOKEN_PATH_DEFAULT)
        )
    )


def _ms_graph_admin_flag_path() -> Path:
    return Path(
        os.environ.get(
            "MS_GRAPH_ADMIN_FLAG_PATH", str(MS_GRAPH_ADMIN_FLAG_PATH_DEFAULT)
        )
    )


def _connections():
    """Lazy-import the connections resolver (keeps the Slack channel out of the
    import-time graph, mirrors routes/integrations.py)."""
    repo_root = Path(__file__).resolve().parents[3]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from neo.core import connections  # noqa: WPS433
    return connections


def _integrations_registry():
    """Lazy-import the integrations registry (source of truth for the
    per-slug token_file / flag_file layout), mirroring routes/integrations.py."""
    repo_root = Path(__file__).resolve().parents[3]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from neo.core import integrations_registry  # noqa: WPS433
    return integrations_registry


# ---------------------------------------------------------------------------
# Google SECONDARY-IDENTITY connect flow (distinct from SSO login)
# ---------------------------------------------------------------------------
#
# The plain /auth/google/login route is login-only: it requests
# "openid email profile" and gates the returned email on VULCAN_ALLOWED_EMAILS.
# That can neither sign in a personal gmail (not on the allow-list) nor grant
# any Google API scope. Linking a SECONDARY Google identity (e.g. the primary
# user's personal account so the assistant can write its calendar) needs a
# separate flow that: (1) requests the real API scopes with offline access +
# forced consent so we get a durable refresh token, (2) does NOT re-gate on the
# allow-list — the ALREADY-authenticated primary session IS the authorization —
# and (3) persists the token to that integration's own credential file rather
# than the login-user's namespace.
#
# The redirect URI is REUSED from the login callback (/auth/google/callback,
# route name "provider_callback") so no new URI has to be registered in the
# Google Cloud console. The callback tells the two flows apart via the
# ``google_connect`` session key set here.
#
# EVERY SLUG IN HERE MUST HAVE A REGISTRY ROW. A target without ``per_user``
# persists through ``_persist_google_connect_token``, which resolves the
# destination from the row's ``token_file`` -- so a slug the registry has
# never heard of raises RuntimeError at the END of the handshake, after the
# person has already granted Google the scopes. (That was "google_contacts",
# for some weeks: a consent screen that could only ever fail.)
# ``test_google_connect_targets_have_registry_rows`` enforces this now.
# Before adding a target, ask whether it is a new CONNECTION at all or just a
# narrower ask on google_personal -- usually it is the latter, and that is a
# ``?scopes=`` key in GOOGLE_PERSONAL_SCOPE_CHOICES, not a row.
_STATIC_GOOGLE_CONNECT_TARGETS: dict[str, dict[str, Any]] = {
    "google_youtube": {
        # ORG SLOT: one flat credential the whole deployment uploads through,
        # so connecting it is SUPER-ADMIN ONLY: an ordinary member
        # must not be able to repoint the company channel at their own
        # YouTube account.
        "display_name": "YouTube (company channel)",
        # YouTube Data API v3 for the video-upload workflow. youtube.upload is
        # the write scope (videos().insert); youtube.readonly lets us verify
        # which channel the token points at before publishing. openid/email/
        # profile identify the connected account for the dashboard card.
        # No expected_account — the admin picks whichever Google account owns the
        # company YouTube channel when they tap Connect; hard-gating an email we
        # don't know would just reject the right sign-in.
        "scopes": [
            "openid",
            "email",
            "profile",
            "https://www.googleapis.com/auth/youtube.upload",
            "https://www.googleapis.com/auth/youtube.readonly",
        ],
    },
    "google_personal": {
        # PER-USER Google. Every other target in this table is an ORG-level
        # slot: one flat credential file the whole deployment shares. This one
        # is the opposite — the token lands in the CONSENTING USER's own
        # namespace (users/<email>/google_personal_token.json), so each user's
        # tasks use their own Google and nobody else's. The four
        # existing Google rows were all the primary user's identities, and a teammate had
        # no way to connect their own.
        #
        # ``per_user`` is what routes the callback to the per-user namespace
        # (see _persist_google_personal_token); the registry row carries
        # per_user_only=True so READS resolve there too, for everyone
        # including the primary — the same belt the "slack" row uses.
        #
        # No expected_account: whatever Google address the signed-in person
        # consents with IS their account. Guarding it would mean knowing
        # someone's personal gmail in advance, which we don't and shouldn't.
        "per_user": True,
        "display_name": "Google (your account)",
        # The DEFAULT ask is the full menu offered in an earlier task. A user can
        # narrow it at connect time with ?scopes=gmail_read,calendar (see
        # GOOGLE_PERSONAL_SCOPE_CHOICES) — their picks were still pending when
        # this shipped, and a scope list in code would need a deploy to change.
        # Every scope here is already consented on this OAuth client by the
        # account-pinned secondary targets and the former google_contacts one, so
        # no new Google verification is involved.
        #
        # CONTACTS IS A SCOPE HERE, NOT A SLUG. There used to be
        # a "google_contacts" entry in this table for the people typeahead.
        # It had no registry row, and every non-per_user target persists via
        # the row's token_file -- so completing that consent screen raised
        # RuntimeError AFTER Google had already granted the scopes. Rather
        # than mint a row for it, contacts folds in here as two scopes a
        # person can ask for with ?scopes=contacts: after the account-
        # dimension work, "one Google row, narrowed scopes" is the shape of
        # the whole Google perimeter, and a per-purpose row would re-create
        # the sprawl that change removed.
        "scopes": [
            "openid",
            "email",
            "profile",
            "https://www.googleapis.com/auth/gmail.readonly",
            "https://www.googleapis.com/auth/gmail.compose",
            "https://www.googleapis.com/auth/calendar.readonly",
            "https://www.googleapis.com/auth/calendar.events",
            "https://www.googleapis.com/auth/drive.readonly",
            "https://www.googleapis.com/auth/drive.file",
            "https://www.googleapis.com/auth/contacts.readonly",
            # otherContacts = people you have corresponded with but never
            # saved. _contacts_google calls otherContacts.search FIRST, so
            # without this the typeahead's main source is silently empty.
            "https://www.googleapis.com/auth/contacts.other.readonly",
        ],
    },
    "google_admin": {
        # ORG SLOT, and the most privileged one in this table: a Workspace
        # super-admin grant that reads the whole directory and unassigns
        # licences. SUPER-ADMIN ONLY.
        "display_name": "Google Workspace Admin",
        # Google Workspace admin for the license-offboarding workflow:
        # directory READ (enumerate users, never write/suspend from here) +
        # License Manager (list + unassign Workspace licenses while keeping
        # the accounts). Must be consented by a Workspace super-admin —
        # a non-admin grant yields tokens whose Admin SDK calls 403.
        "scopes": [
            "openid",
            "email",
            "profile",
            "https://www.googleapis.com/auth/admin.directory.user.readonly",
            "https://www.googleapis.com/auth/apps.licensing",
            # The sign-in log, for an app a super admin lets read it
            # (the plugin's read_org).
            "https://www.googleapis.com/auth/admin.reports.audit.readonly",
        ],
    },
}


# Account-pinned SECONDARY identities (a person's personal Google account,
# linked so the assistant can read/draft/schedule there) are ORG DATA, not
# code: they come from the org setting ``google_secondary_identities`` (JSON
# list of {"slug", "expected_account", optional "scopes"/"display_name"}).
# Each slug must also have an integrations registry row (seeded as an
# org_rows integration) carrying its token_file. Without the setting there
# are none, and the static targets above are the whole table.
_SECONDARY_DEFAULT_SCOPES = [
    "openid",
    "email",
    "profile",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/drive.readonly",
    # calendar.readonly LISTS calendars (resolve a named one to its id);
    # calendar.events alone cannot enumerate them.
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/calendar.events",
]


def _secondary_google_targets() -> dict[str, dict[str, Any]]:
    try:
        rows = _org_settings.google_secondary_identities()
    except Exception:  # noqa: BLE001 - unreadable settings = no extra targets
        log.warning("google_connect: secondary identities unreadable", exc_info=True)
        return {}
    out: dict[str, dict[str, Any]] = {}
    for slug, cfg in rows.items():
        account = str(cfg.get("expected_account") or "").strip()
        if not account:
            continue  # unpinned would make it an org slot; refuse to guess
        entry: dict[str, Any] = {
            "scopes": list(cfg.get("scopes") or _SECONDARY_DEFAULT_SCOPES),
            # Guard: refuse to write this slot unless the account that just
            # consented is exactly this one, so a stray work-account sign-in
            # can't clobber the personal token.
            "expected_account": account,
        }
        if cfg.get("display_name"):
            entry["display_name"] = str(cfg["display_name"])
        out[slug] = entry
    return out


class _GoogleConnectTargets(_abc.Mapping):
    """Static targets + the org's account-pinned secondary identities,
    resolved on every lookup so a settings change needs no restart."""

    def _all(self) -> dict[str, dict[str, Any]]:
        merged = dict(_secondary_google_targets())
        merged.update(_STATIC_GOOGLE_CONNECT_TARGETS)  # code targets win
        return merged

    def __getitem__(self, key: str) -> dict[str, Any]:
        return self._all()[key]

    def __iter__(self):
        return iter(self._all())

    def __len__(self) -> int:
        return len(self._all())


GOOGLE_CONNECT_TARGETS: _abc.Mapping = _GoogleConnectTargets()


# Narrowing menu for the PER-USER Google connect (?scopes=a,b,c on
# /auth/google/connect/google_personal). Short keys so a CONNECT_CARD or a
# link in a thread stays readable; unknown keys are ignored rather than
# fatal, and an empty/absent selection falls back to the target's full list.
# openid/email/profile always ride along — the callback needs the email claim
# to label the connection.
GOOGLE_PERSONAL_SCOPE_CHOICES: dict[str, tuple[str, ...]] = {
    "gmail_read": ("https://www.googleapis.com/auth/gmail.readonly",),
    "gmail_compose": ("https://www.googleapis.com/auth/gmail.compose",),
    "gmail": (
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.compose",
    ),
    "calendar_read": ("https://www.googleapis.com/auth/calendar.readonly",),
    "calendar": (
        "https://www.googleapis.com/auth/calendar.readonly",
        "https://www.googleapis.com/auth/calendar.events",
    ),
    "drive_read": ("https://www.googleapis.com/auth/drive.readonly",),
    "drive": (
        "https://www.googleapis.com/auth/drive.readonly",
        "https://www.googleapis.com/auth/drive.file",
    ),
    # Both halves of the typeahead: saved contacts AND prior correspondents
    # (otherContacts). Picking one without the other leaves _contacts_google
    # half-blind, and the old google_contacts target asked for both.
    "contacts": (
        "https://www.googleapis.com/auth/contacts.readonly",
        "https://www.googleapis.com/auth/contacts.other.readonly",
    ),
}

_GOOGLE_PERSONAL_BASE_SCOPES = ("openid", "email", "profile")


def _google_personal_scopes(cfg: dict[str, Any], selection: str | None) -> list[str]:
    """Resolve the scope list to request for a per-user Google connect.

    ``selection`` is the raw ?scopes= query value (comma/space separated keys
    from GOOGLE_PERSONAL_SCOPE_CHOICES). Anything unrecognized is dropped; if
    nothing recognizable survives we ask for the target's full default list
    rather than a login-only token, because a login-only token is exactly the
    useless artifact this whole change exists to replace.
    """
    keys = [k for k in (selection or "").replace(",", " ").split() if k]
    picked: list[str] = []
    for key in keys:
        for scope in GOOGLE_PERSONAL_SCOPE_CHOICES.get(key.strip().lower(), ()):
            if scope not in picked:
                picked.append(scope)
    if not picked:
        return list(cfg["scopes"])
    return list(_GOOGLE_PERSONAL_BASE_SCOPES) + picked


# ---------------------------------------------------------------------------
# WHO may run a given connect target
# ---------------------------------------------------------------------------
#
# "Are you signed in?" is not enough for /auth/google/connect/<slug>.
# It is right for a target whose token lands in the CONSENTING PERSON's own
# namespace, and wrong for an ORG slot — one flat credential file the whole
# deployment reads. Org connections (the YouTube channel, or the Workspace
# super-admin grant google_admin, with directory + license-manager reach over
# every employee) can only be changed by an admin, so a member tapping
# "Connect" cannot repoint one at their own account.
#
# An account-pinned secondary target already carried the right answer in miniature:
# ``expected_account`` refuses to write the slot unless the account that
# consented is exactly the declared one, so an org slot pinned to one address
# cannot be repointed no matter who starts the handshake. The gate below is
# the general form of that same idea.
#
# A target is OPEN to any signed-in user when it is either:
#   * ``per_user``        — the token lands in users/<their email>/..., so the
#                           worst they can overwrite is their own credential;
#   * ``expected_account``— the slot is pinned to one Google address and the
#                           callback refuses anything else.
# Everything else is an ORG slot and needs a SUPER ADMIN. Targets are judged
# by what they DECLARE, so a new entry that declares neither is gated by
# default — the failure mode of forgetting is "too strict", not "wide open".
def _connect_denied_page(display: str):
    return render_finish_page(
        ok=False,
        title="Not allowed — Neo",
        heading="That connection is org-wide",
        body_html=(
            f"<p><strong>{html.escape(display)}</strong> is a shared credential for the "
            "whole workspace, not a personal one. Connecting it would repoint everyone's "
            "access at the account you sign in with, so it takes a super admin. Nothing "
            "was changed.</p>"
            "<p>Ask a super admin to connect it, or connect your own Google account "
            "instead.</p>"
        ),
        back_href="/app",
        status_code=403,
    )


def _connect_target_is_org_scoped(cfg: dict[str, Any]) -> bool:
    """True when this target writes a credential the whole deployment shares
    AND nothing else already pins it. See the block comment above."""
    if cfg.get("per_user"):
        return False
    if (cfg.get("expected_account") or "").strip():
        return False
    return True


def _connect_requester_may_use_org_slot(request: Request, email: str) -> bool:
    """Super-admin check for an ORG connect target.

    Goes through ``workspace_guard.requester_is_super_admin`` — the same
    helper that decides whether a turn may edit Neo at all, and the same one
    ``neo_promote`` approvals run through — so "who may repoint the org's
    Google" cannot drift from "who may change Neo". It reads the users table
    and fails CLOSED on an unknown email or a store that will not answer; the
    session's own ``role`` is deliberately NOT consulted, because it is a
    snapshot taken at login and a demotion must take effect immediately.

    The one exemption is a deployment with multi-user mode OFF. There are no
    role rows there at all — ``VULCAN_ALLOWED_EMAILS`` is the entire roster,
    hand-maintained by whoever runs the box — so there is no member/admin
    distinction to enforce and a role check would simply lock everyone out of
    their own org connections. Somebody who does have a role row is held to it.
    """
    from ..org_connection_gate import is_administrator  # noqa: WPS433
    return is_administrator(request, email)


def _persist_google_personal_token(
    slug: str, token: dict[str, Any], connected_email: str, user_email: str,
) -> Path:
    """Persist a PER-USER Google identity into ``user_email``'s own namespace.

    The sibling ``_persist_google_connect_token`` writes the registry row's
    single flat ``token_file`` — right for an org slot (one YouTube channel,
    one Workspace admin grant), wrong for "my Google account", where two
    people connecting would mean the second clobbering the first.

    Routing goes through ``connections.token_path`` / ``flag_path``, the same
    resolver every reader uses, so the file lands exactly where
    ``credentials_for(person, slug)`` will look for it. The row is declared
    ``per_user_only``, so that resolves to users/<email>/... for EVERYONE,
    primary included — there is deliberately no flat fallback to clobber.

    The blob carries client_id/secret/token_uri so both the dashboard Refresh
    action and a runtime ``google.oauth2.credentials.Credentials`` build can
    refresh against the web client that minted it.
    """
    conns = _connections()
    target = conns.token_path(user_email, slug)
    # ONE SLOT PER GOOGLE ADDRESS. The unnamed slot
    # used to be the only one, so connecting a second Google account
    # overwrote the first. Every address now lands in its
    # own account slot (users/<email>/accounts/<google address>/), and the
    # unnamed slot -- the one every existing reader resolves -- is written
    # only when it is empty, unlabelled, or already this same address. A
    # second address therefore never clobbers the default; an old
    # single-slot token stays readable exactly where it was.
    named = None
    addr = (connected_email or "").strip().lower()
    if addr:
        try:
            named = conns.token_path(user_email, slug, account=addr)
        except ValueError:
            log.warning("google_personal: unusable account label %r", addr)
            named = None
    write_default = True
    if named is not None and target.exists():
        current = (_read_token_account(target) or "").strip().lower()
        write_default = (not current) or current == addr

    now = int(time.time())
    expires_at = int(
        token.get("expires_at") or (now + int(token.get("expires_in", 3600)))
    )
    scope = token.get("scope") or " ".join(
        GOOGLE_CONNECT_TARGETS.get(slug, {}).get("scopes", [])
    )
    if isinstance(scope, (list, tuple)):
        scope = " ".join(scope)
    blob = {
        "access_token": token.get("access_token"),
        "refresh_token": token.get("refresh_token"),
        "scope": scope,
        "token_type": token.get("token_type", "Bearer"),
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": _signin("google")[0].client_id,
        "client_secret": _signin("google")[1],
        "expires_at": expires_at,
        "issued_at": now,
        # The Google address that consented. May differ from the Neo login
        # (a personal gmail connected from a work session) — that is the
        # normal case, not an error.
        "account": connected_email,
        "owner": conns.canonical_user(email=user_email) or user_email,
    }
    # Reuse the registry's atomic writer (temp+fsync+rename+chmod 0640 +
    # setfacl for the turn account) so the session worker can read it.
    writer = _integrations_registry()._atomic_write_token
    written: list[Path] = []
    if named is not None:
        named.parent.mkdir(parents=True, exist_ok=True)
        writer(named, blob)
        written.append(named)
    if write_default:
        writer(target, blob)
        written.append(target)

    # Per-user enable flag, same namespace. Written directly rather than via
    # registry.enable(integ, user) so this works even before the row's flag
    # resolution is exercised, and so a missing flag_file is simply a no-op.
    flags = [conns.flag_path(user_email, slug)]
    if named is not None:
        flags.append(conns.flag_path(user_email, slug, account=addr))
    for flag in flags:
        if flag is None:
            continue
        try:
            flag.parent.mkdir(parents=True, exist_ok=True)
            flag.touch()
            os.chmod(flag, 0o640)
            if shutil.which("setfacl"):
                subprocess.run(
                    ["setfacl", "-m", f"u:{_MS_GRAPH_ACL_READ_USER}:r", str(flag)],
                    check=False, capture_output=True, timeout=10,
                )
        except (OSError, subprocess.SubprocessError):
            log.warning("google_personal: flag write failed on %s", flag,
                        exc_info=True)
    log.info("google_personal: saved %s token for %s at %s",
             slug, user_email, ", ".join(str(p) for p in written))
    return named if (named is not None and not write_default) else target


def _read_token_account(path: Path) -> str | None:
    """The Google address recorded in an existing token blob, else None."""
    try:
        blob = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(blob, dict):
        return None
    val = blob.get("account") or blob.get("email")
    return val if isinstance(val, str) else None


def _ms_graph_user_token_path(email: str | None) -> Path:
    """Resolve the ms_graph token path for a non-admin login email.

    The PRIMARY user (and an unknown/None email) resolves to the legacy
    flat ``ms_graph_token.json`` (honoring the MS_GRAPH_TOKEN_PATH test
    override) so single-tenant behavior is byte-identical. Any other user
    resolves to their per-user namespace via the connections resolver.
    """
    try:
        conns = _connections()
        # PER-LOGIN (raw email) — NOT alias-pooled. Pooling here would route a
        # secondary (admin) account onto the primary's legacy file and
        # OVERWRITE it. Each account persists to its own namespace; pooling for
        # USE is the brain's job (connections.resolve_connection).
        e = (email or "").strip().lower()
        if e and not conns.is_primary(e):
            return conns.token_path(e, "ms_graph")
    except Exception:
        log.warning("ms_graph_persist: connections resolve failed", exc_info=True)
    return _ms_graph_token_path()


def _ms_graph_user_flag_path(email: str | None) -> Path:
    """Companion-flag counterpart to _ms_graph_user_token_path (per-login)."""
    try:
        conns = _connections()
        e = (email or "").strip().lower()
        if e and not conns.is_primary(e):
            fp = conns.flag_path(e, "ms_graph")
            if fp is not None:
                return fp
    except Exception:
        log.warning("ms_graph_persist: connections flag resolve failed", exc_info=True)
    return _ms_graph_flag_path()


def _persist_ms_graph_token(token: dict[str, Any], email: str | None = None) -> Path | None:
    """Persist the Microsoft Graph access+refresh tokens for the Slack channel consumption.

    The token-file contract:
      - Atomic write (tempfile + os.replace) so concurrent readers never see
        a half-written JSON file
      - chmod 0640 + setfacl for the turn account so the session worker can
        read the token regardless of which uid wrote it
      - Companion enable-flag file so the flag-gated wrapper pattern
        treats the integration as live

    Returns the path written, or None if the token didn't carry the fields
    needed for Graph (no access_token / no refresh_token — the latter means
    offline_access wasn't granted and refresh would never work).
    """
    access_token = token.get("access_token")
    refresh_token = token.get("refresh_token")
    if not access_token:
        log.warning("ms_graph_persist: skip — no access_token in OAuth response")
        return None
    if not refresh_token:
        # offline_access scope is required for refresh tokens. Without it
        # the access token would die at 1h with no recovery, so persisting
        # a doomed token is worse than not persisting at all.
        log.warning(
            "ms_graph_persist: skip — no refresh_token (offline_access "
            "missing from granted scopes?)"
        )
        return None

    now = int(time.time())
    expires_in = int(token.get("expires_in", 3600))
    persist = {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": now + expires_in,
        "issued_at": now,
        "scope": token.get("scope", ""),
        "token_type": token.get("token_type", "Bearer"),
        "tenant_id": _signin("microsoft")[0].tenant,
        "client_id": _signin("microsoft")[0].client_id,
        "account": (email or "").strip().lower() or None,
    }

    # Per-login namespace (raw email): primary user → legacy flat
    # ms_graph_token.json; any other account (incl. the admin account) →
    # users/<email>/ms_graph_token.json. The admin identity is no longer a
    # special slot — it's just another of the person's accounts; admin_client()
    # reads the admin account's per-user token via the connections resolver.
    target = _ms_graph_user_token_path(email)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(target.parent), prefix=".ms_graph_token.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(persist, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    try:
        os.chmod(target, 0o640)
    except OSError:
        log.warning("ms_graph_persist: chmod failed on %s", target, exc_info=True)
    if shutil.which("setfacl"):
        try:
            subprocess.run(
                ["setfacl", "-m", f"u:{_MS_GRAPH_ACL_READ_USER}:r", str(target)],
                check=False, capture_output=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            log.warning(
                "ms_graph_persist: setfacl failed on %s", target, exc_info=True
            )

    # Companion flag file (best-effort). The Slack channel reads this to gate Graph
    # access in the same way clickup_enabled.flag works.
    flag = _ms_graph_user_flag_path(email)
    try:
        flag.touch()
        os.chmod(flag, 0o640)
        if shutil.which("setfacl"):
            subprocess.run(
                ["setfacl", "-m", f"u:{_MS_GRAPH_ACL_READ_USER}:r", str(flag)],
                check=False, capture_output=True, timeout=10,
            )
    except OSError:
        log.warning("ms_graph_persist: flag touch failed on %s", flag, exc_info=True)

    log.info(
        "ms_graph_persist: saved token expires_at=%d refresh_token=%s",
        persist["expires_at"], "present",
    )
    return target


def _persist_google_token(token: dict[str, Any], email: str | None,
                          person: str | None = None) -> Path | None:
    """Persist a Google OAuth token to the logged-in user's connection namespace.

    P2b scope: this only writes for NON-PRIMARY users (each new user's
    Google identity lands at users/<email>/oauth_tokens.json via the
    connections resolver). The PRIMARY user is intentionally a
    no-op so behavior stays byte-identical to today — the primary user's
    oauth_tokens.json is provisioned by the separate Slack channel flow,
    and the web app Google client only requests login scopes
    ('openid email profile'), so overwriting the primary's full-scope
    Drive/Gmail token here would be destructive.

    Returns the path written, or None if skipped (primary, no access_token,
    or a resolver error).
    """
    access_token = token.get("access_token")
    if not access_token:
        return None
    try:
        conns = _connections()
        # Per-login (raw email), not alias-pooled — same reasoning as MS.
        e = (email or "").strip().lower()
        if conns.is_primary(e):
            # Primary stays on its own provisioning path.
            return None
        p = (person or "").strip().lower()
        if p and p != e:
            # A linked login: the token belongs to the PERSON, as this
            # account, never their default google_primary slot.
            if conns.is_primary(p):
                return None
            target = conns.token_path(p, "google_primary", account=e)
        else:
            target = conns.token_path(e, "google_primary")
    except Exception:
        log.warning("google_persist: connections resolve failed", exc_info=True)
        return None
    # SIGNING IN TO NEO IS NOT A GOOGLE CONNECTION. The sign-in
    # client asks for openid/email/profile only, so this token can read no
    # mail, no Drive, no calendar and has no refresh token. Writing it into
    # the google_primary DATA slot made "Google" read Connected for every
    # member who signed in. The person connects Google (google_personal)
    # when they want Neo to work their account.
    from neo.core.integrations_registry import is_login_only_token
    if is_login_only_token(token):
        log.info("google_persist: login-only token for %s not stored as a connection", e)
        return None

    now = int(time.time())
    expires_in = int(token.get("expires_in", 3600))
    persist = {
        "access_token": access_token,
        "expires_at": now + expires_in,
        "issued_at": now,
        "scope": token.get("scope", ""),
        "token_type": token.get("token_type", "Bearer"),
        "account": e,
    }
    if token.get("refresh_token"):
        persist["refresh_token"] = token["refresh_token"]
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(target.parent), prefix=".oauth_tokens.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(persist, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    try:
        os.chmod(target, 0o640)
    except OSError:
        log.warning("google_persist: chmod failed on %s", target, exc_info=True)
    if shutil.which("setfacl"):
        try:
            subprocess.run(
                ["setfacl", "-m", f"u:{_MS_GRAPH_ACL_READ_USER}:r", str(target)],
                check=False, capture_output=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            log.warning("google_persist: setfacl failed on %s", target, exc_info=True)
    log.info("google_persist: saved token for non-primary user at %s", target)
    return target


def _persist_google_connect_token(
    slug: str, token: dict[str, Any], email: str,
) -> Path:
    """Persist a linked SECONDARY Google identity to its own credential file.

    Unlike ``_persist_google_token`` (which routes to the LOGIN user's
    per-user namespace), this writes straight to the registry row's fixed
    ``token_file`` (e.g. ``oauth_tokens_gmail_<name>.json``) — the exact
    path the Slack channel wrapper / runtime snippets read. The blob carries the
    full Google-creds shape (client_id/secret/token_uri) so BOTH the dashboard
    Refresh (integrations_registry._google_refresh_form) and any runtime
    ``google.oauth2.credentials.Credentials`` build can refresh against the
    same web client that minted it. Also flips the row's enable-flag on.
    """
    registry = _integrations_registry()
    integ = registry.get_integration(slug)
    if integ is None or not integ.token_file:
        raise RuntimeError(f"no token_file for connect target {slug}")

    now = int(time.time())
    expires_at = int(
        token.get("expires_at") or (now + int(token.get("expires_in", 3600)))
    )
    scope = token.get("scope") or " ".join(
        GOOGLE_CONNECT_TARGETS.get(slug, {}).get("scopes", [])
    )
    if isinstance(scope, (list, tuple)):
        scope = " ".join(scope)
    blob = {
        "access_token": token.get("access_token"),
        "refresh_token": token.get("refresh_token"),
        "scope": scope,
        "token_type": token.get("token_type", "Bearer"),
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": _signin("google")[0].client_id,
        "client_secret": _signin("google")[1],
        "expires_at": expires_at,
        "issued_at": now,
        "account": email,
    }
    target = registry.creds_dir() / integ.token_file
    # Reuse the registry's atomic writer (temp+fsync+rename+chmod 0640 +
    # setfacl for the turn account) so the session worker can read it.
    registry._atomic_write_token(target, blob)
    # Flip the enable-flag on (idempotent) so the flag-gated wrapper treats
    # the identity as live. user=None → legacy flat flag path for this row.
    try:
        registry.enable(integ, _connections().AUTOMATION_PRINCIPAL())
    except Exception:
        log.warning("google_connect: enable flag failed for %s", slug, exc_info=True)
    log.info("google_connect: saved token for %s at %s", slug, target)
    return target


def _templates(request: Request) -> Jinja2Templates:
    return request.app.state.templates


# --- Dev-only magic-link sign-in (staging test access) ----
# DEAD ON PROD by double gate: 404 unless VULCAN_ENV != "prod", and the token
# must be signed with THIS box's VULCAN_SESSION_SECRET (unforgeable off-box).
# Mints a session only for an email already on the env allowlist; tokens
# expire in 1h. Generate on the box:
#   python3 -c "from itsdangerous import TimestampSigner; import os; \
#     print(TimestampSigner(os.environ['VULCAN_SESSION_SECRET'], salt='dev-login')\
#     .sign(b'alex@example.com').decode())"
@router.get("/auth/dev-login")
def dev_login(request: Request, token: str = ""):
    import os as _os
    if _os.environ.get("VULCAN_ENV", "prod") == "prod":
        return HTMLResponse("Not found", status_code=404)
    from itsdangerous import BadSignature, TimestampSigner
    secret = _os.environ.get("VULCAN_SESSION_SECRET") or ""
    if not (secret and token):
        return HTMLResponse("Missing token", status_code=400)
    try:
        email = TimestampSigner(secret, salt="dev-login").unsign(
            token.encode(), max_age=3600
        ).decode().strip().lower()
    except BadSignature:
        return HTMLResponse("Invalid or expired link", status_code=403)
    if not is_email_allowed_multi(email) or _account_deleted(request, email):
        return HTMLResponse("Not allowed", status_code=403)
    user_id = None
    user_role = None
    # The display name comes from the users row (or the email's local part),
    # never a hardcoded person: this route also signs in the first admin of a
    # fresh instance (tools/instance_admin.py), who is not the original deployment's owner.
    display_name = email.split("@")[0]
    if multi_user_enabled():
        try:
            store = request.app.state.store
            canon = _identity_link._canonical(store, email)
            row = store.get_user(canon) if canon != email else None
            if row:
                email = canon
            else:
                row = store.upsert_user(email, None, "dev-link")
            user_id = row.get("id")
            user_role = row.get("role")
            display_name = row.get("name") or display_name
        except Exception:
            log.exception("dev-login upsert failed (session still set)")
        _refuse_removed(request, email)
    request.session["user"] = {
        "email": email, "name": display_name, "provider": "dev-link",
        "user_id": user_id, "role": user_role,
    }
    log.info("dev-login session minted for %s", email)
    return RedirectResponse("/app/", status_code=302)


_MS_GENERIC_TENANTS = ("", "common", "organizations", "consumers")
_GUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def _ms_pinned_tids(client=None) -> set[str] | None:
    """The Entra tenant ids a Microsoft sign-in may come from, or None when
    the org has not pinned one (tenant 'common': the directory must then own
    the email's domain, see ``ms_tenant``). A tenant configured by DOMAIN resolves to its id
    through the discovery document's issuer; if that can't be read the set is
    EMPTY, i.e. fail closed -- a pinned org never silently reopens."""
    try:
        tenant = str(_signin("microsoft")[0].tenant or "").strip().lower()
    except Exception:  # noqa: BLE001
        log.warning("microsoft tenant lookup failed", exc_info=True)
        return set()
    if tenant in _MS_GENERIC_TENANTS:
        return None
    if _GUID_RE.fullmatch(tenant):
        return {tenant}
    issuer = ""
    try:
        issuer = str((getattr(client, "server_metadata", None) or {}).get("issuer") or "")
    except Exception:  # noqa: BLE001
        issuer = ""
    m = _GUID_RE.search(issuer)
    return {m.group(0).lower()} if m else set()


def _user_from_session(request: Request) -> dict[str, Any] | None:
    return request.session.get("user")


def safe_next(raw: str | None) -> str | None:
    r"""A post-login redirect target, or None if it isn't safely same-origin.

    ONE validator, used both where ?next= is stashed and where it is consumed —
    two copies of a security check drift apart.

    The interesting rejection is the BACKSLASH. Browsers normalise `\` to `/`
    in the authority position, so "/\evil.com" and "/\/evil.com" navigate to
    evil.com even though both start with a single "/" and contain no colon.
    The first version of this check (Neo's own) allowed them,
    which turns the login flow into an open redirect — the classic phishing
    shape: a link that really does land on <public host>/login, and bounces
    somewhere else after sign-in.
    """
    nxt = (raw or "").strip()
    if not nxt.startswith("/"):
        return None                      # absolute URL, scheme-relative, junk
    if nxt.replace("\\", "/").startswith("//"):
        return None                      # //host and /\host and /\/host
    if ":" in nxt.split("#", 1)[0].split("?", 1)[0]:
        return None                      # javascript:, data:, http: in the path
                                         # (a ":" in the #fragment is an app's own route)
    if "\\" in nxt:
        return None                      # nothing legitimate needs one
    return nxt


def login_foot_domain() -> str:
    """The org's sign-in domain for the login footer ('' when it has none)."""
    try:
        from neo.core import org_config
        doms = sorted(org_config.allowed_email_domains())
        return doms[0] if doms else ""
    except Exception:  # noqa: BLE001
        return ""


def login_instance(request) -> str:
    """Which instance this sign-in page belongs to: "<org name> · <host>".

    Every instance's login looked identical, so a
    device or a bookmark pointed at the wrong server gave no sign of it. The
    host is the request's own (behind the trusted proxy, the public one).
    """
    host = ""
    try:
        host = (request.headers.get("x-forwarded-host") or request.url.hostname or "")
        host = host.split(",")[0].strip()
    except Exception:  # noqa: BLE001
        host = ""
    name = ""
    try:
        from neo.core import org_config
        name = (org_config.get("org_name") or "").strip()
    except Exception:  # noqa: BLE001
        name = ""
    return " · ".join(p for p in (name, host) if p)


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    # Deep links (e.g. an auth-gated attachment opened in a fresh tab) arrive
    # with ?next=<path>; stash it so the OAuth callback can land the user back
    # on what they actually clicked. Same-origin relative paths only — an
    # absolute URL or scheme-relative //host would be an open redirect.
    nxt = safe_next(request.query_params.get("next"))
    # STAY SIGNED IN.
    # A signed-out browser that last signed in with Microsoft goes straight
    # back through Microsoft, silently, instead of stopping on this page.
    # The iOS app never takes the silent server-side hop: it would leave this
    # host inside the WebView (Capacitor sends it to Safari). Its provider
    # buttons go through the native auth sheet instead (neo/web/native_auth.py).
    native_app = _native_auth.is_native_ios(request)
    # An app sign-in left unfinished in this browser is not this one.
    left = request.session.get(_native_auth.HANDOFF_KEY)
    if left and not _native_auth.valid_nonce(left):
        request.session.pop(_native_auth.HANDOFF_KEY, None)
    silent = None if native_app else _silent_relogin_target(request)
    if nxt:
        # Already signed in? Then the login page would be a dead stop — bounce
        # straight to the destination (an app host redirects its signed-out
        # navigations here, and "signed out" there only means the app TOKEN
        # was missing or expired, not that the Neo session is).
        if _user_from_session(request):
            return RedirectResponse(nxt, status_code=302)
        request.session["post_login_next"] = nxt
    if silent:
        return RedirectResponse(silent, status_code=302)
    templates = _templates(request)
    # Which buttons render is the EFFECTIVE sign-in set: org toggle AND a
    # configured client (an instance with no OAuth app shows password only).
    try:
        from .org_config import sign_in_methods
        methods = sign_in_methods(getattr(request.app.state, "store", None))
    except Exception:  # noqa: BLE001 — settings unreadable: today's behaviour
        methods = {"password": False,
                   "google": provider_configured("google"),
                   "microsoft": provider_configured("microsoft")}
    # First-run: no admin yet -> the installer's /setup link is the way in.
    setup_open = False
    try:
        from .first_run import setup_open as _setup_open
        setup_open = _setup_open(getattr(request.app.state, "store", None))
    except Exception:  # noqa: BLE001
        pass
    return templates.TemplateResponse(
        request,
        "login.html",
        {
            "google_configured": methods["google"],
            "microsoft_configured": methods["microsoft"],
            "sign_in": methods,
            "setup_open": setup_open,
            "error": None,
            "notice": ("Your password was changed. Sign in with your new password."
                       if request.query_params.get("reset") == "done"
                       else "Your account was deleted. You are signed out everywhere."
                       if request.query_params.get("deleted") == "1" else None),
            "email": "",
            "foot_domain": login_foot_domain(),
            "instance": login_instance(request),
            "native_app": native_app,
        },
    )


# --- iOS app: provider sign-in in the native auth sheet --------
# Protocol + threat model: neo/web/native_auth.py.

@router.post("/auth/native/begin")
def native_auth_begin(request: Request):
    if request.headers.get(_native_auth.APP_RETURN_HEADER) != "1":
        # An old copy of the page would wait on neo:// for an answer that never
        # comes there. Refused, it opens /login, which loads the current script.
        return JSONResponse({"error": "reload"}, status_code=409)
    to = _native_auth.return_to(request.headers.get(_native_auth.RETURN_TO_HEADER))
    if not to and _native_auth.https_only():
        return JSONResponse({"error": _native_auth.APP_TOO_OLD}, status_code=409)
    nonce = _native_auth.new_nonce(to=to)
    if not nonce:
        return JSONResponse({"error": "not_configured"}, status_code=503)
    request.session[_native_auth.NONCE_KEY] = nonce
    return JSONResponse({"nonce": nonce, **_native_auth.target_json(_native_auth.answer_target(nonce))})


@router.get("/auth/{provider}/native-start")
def native_auth_start(request: Request, provider: str, n: str = ""):
    if provider not in ("google", "microsoft"):
        return HTMLResponse(f"Unknown provider: {html.escape(provider)}", status_code=404)
    if not _native_auth.valid_nonce(n):
        return _native_auth.expired_page()
    if _native_auth.app_device(request) == "no":
        return _native_auth.elsewhere_page()
    # Remembered on the AUTH SHEET's session; the callback answers with a code
    # for the app instead of a signed-in page.
    request.session[_native_auth.HANDOFF_KEY] = n
    return RedirectResponse(f"/auth/{provider}/login?interactive=1", status_code=302)


def _hand_to_app(request: Request, user: dict[str, Any], nonce: str):
    """The sheet's last page: this sign-in's answer, for the app that began it."""
    code = _native_auth.mint_code(user, nonce)
    if not code:
        log.info("native_auth_attempt_over provider=%s", user.get("provider"))
        return _native_auth.expired_page()
    return _native_auth.finish_page(
        request, f"This signs the Neo app in as <b>{html.escape(user['email'])}</b>.",
        _native_auth.callback_url(code, nonce, request))


@router.get("/auth/native/redeem")
def native_auth_redeem(request: Request, code: str = ""):
    nonce = request.session.pop(_native_auth.NONCE_KEY, None)
    user = _native_auth.redeem_code(code, nonce)
    if not user or _account_deleted(request, user.get("email")):
        log.info("native_auth_redeem_refused has_nonce=%s", bool(nonce))
        return RedirectResponse("/login?manual=1", status_code=302)
    _establish_session(request, user)
    log.info("native_auth_redeemed provider=%s email=%s", user.get("provider"), user.get("email"))
    nxt = safe_next(request.session.pop("post_login_next", None))
    resp = RedirectResponse(nxt or "/app/", status_code=302)
    set_login_hint(resp, user.get("provider") or "", user.get("email") or "")
    return resp


def _refuse_removed(request: Request, email: str) -> None:
    """Raise ``MemberRemoved`` if an admin removed this person. Asked once
    more after the users row is written, for a removal that landed between."""
    if multi_user_enabled():
        from neo.core import removed_members  # noqa: WPS433
        if removed_members.refused(request.app.state.store, email):
            raise removed_members.MemberRemoved()


def _account_deleted(request: Request, email: str | None) -> bool:
    """Did this address delete its account (and nobody invited it back)?
    An unreadable database counts as yes: a sign-in can be tried again."""
    if not multi_user_enabled():
        return False
    from neo.core import deleted_accounts  # noqa: WPS433
    try:
        return deleted_accounts.refused(request.app.state.store, email)
    except Exception:  # noqa: BLE001
        log.exception("deleted-account check failed (treating as refused)")
        return True


async def _account_deleted_async(request: Request, email: str | None) -> bool:
    """The same check for async handlers: its SQL runs in the pool, not on the
    event loop."""
    from starlette.concurrency import run_in_threadpool  # noqa: WPS433
    return await run_in_threadpool(_account_deleted, request, email)


def _establish_session(request: Request, user: dict[str, Any]) -> None:
    """Make ``user`` the active identity and append it to the roster."""
    email = user["email"]
    _refuse_removed(request, email)
    request.session["user"] = dict(user)
    # MULTI-ACCOUNT (shared-iPad model): the session keeps
    # a roster of every identity signed in on this browser; a fresh login
    # APPENDS (dedup by email) and becomes active. /auth/switch flips the
    # active one; /auth/logout-one removes a single identity.
    try:
        roster = [a for a in (request.session.get("accounts") or [])
                  if isinstance(a, dict) and a.get("email")]
        roster = [a for a in roster if a["email"].lower() != email.lower()]
        roster.append({k: user.get(k) for k in _native_auth.USER_KEYS})
        request.session["accounts"] = roster[-5:]  # sane cookie-size cap
    except Exception:  # noqa: BLE001 — roster is additive
        pass


# --- linking a second login to one person -------------------------

_LINK_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Link your account</title>
<style>body{{font-family:system-ui,sans-serif;max-width:30rem;margin:3rem auto;padding:0 1rem}}
button{{display:block;width:100%;margin:.6rem 0;padding:.8rem;font-size:1rem;border-radius:.5rem}}
</style></head><body>
<h1>Is this a second login for you?</h1>
<p>You signed in as <b>{email}</b>. An account with your name already exists
here. If it is yours, link this login to it: you will keep your existing
role, tasks and settings whichever address you sign in with.</p>
<form method="post" action="/auth/link/choose">
<input type="hidden" name="nonce" value="{nonce}">
<button name="action" value="link">Link it: sign in with my existing account</button>
<button name="action" value="separate">No, create a separate account</button>
</form></body></html>"""


@router.get("/auth/link")
def link_page(request: Request):
    pending = _identity_link.take_pending(request.session)
    if not pending:
        return RedirectResponse("/login", status_code=302)
    import secrets as _secrets
    nonce = _secrets.token_urlsafe(16)
    request.session["link_nonce"] = nonce
    return HTMLResponse(_LINK_PAGE.format(email=html.escape(pending["email"]),
                                          nonce=nonce))


@router.post("/auth/link/choose")
async def link_choose(request: Request):
    form = await request.form()
    pending = _identity_link.take_pending(request.session)
    want = request.session.pop("link_nonce", None)
    if (not pending or not want or form.get("nonce") != want
            or await _account_deleted_async(request, pending["email"])):
        return RedirectResponse("/login", status_code=302)
    request.session.pop(_identity_link.PENDING_KEY, None)
    nonce = pending.get("native_nonce")
    if form.get("action") == "link":
        # The NEXT sign-in (with the existing account) writes the alias.
        _identity_link.start_intent(request.session, pending=pending["email"])
        if nonce:
            request.session[_native_auth.HANDOFF_KEY] = nonce
        return RedirectResponse("/login?pick=1", status_code=302)
    # Explicitly separate: now (and only now) the new row is created.
    request.session[_identity_link.DECLINED_KEY] = pending["email"]
    decided = await run_in_threadpool(
        _identity_link.resolve_login, request.app.state.store, request.session,
        pending["email"], pending.get("name"), pending.get("provider") or "")
    user = decided["user"]
    if nonce:
        return _hand_to_app(request, user, nonce)
    await run_in_threadpool(_establish_session, request, user)
    resp = RedirectResponse("/app/", status_code=302)
    set_login_hint(resp, user.get("provider") or "", pending["email"])
    return resp


@router.post("/auth/link/start")
async def link_start(request: Request):
    """Signed-in user: link the NEXT login to this account."""
    user = _user_from_session(request)
    if not user or not user.get("email"):
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    provider = (body or {}).get("provider") or "google"
    if provider not in ("google", "microsoft"):
        return JSONResponse({"error": "bad_provider"}, status_code=400)
    _identity_link.start_intent(request.session, canonical=user["email"])
    return {"ok": True, "next": f"/auth/{provider}/login?interactive=1",
            "expires_in": _identity_link.INTENT_TTL}


@router.get("/auth/{provider}/login")
async def provider_login(request: Request, provider: str):
    if provider not in ("google", "microsoft"):
        return HTMLResponse(f"Unknown provider: {html.escape(provider)}", status_code=404)
    # An org that switched this provider OFF exposes no sign-in through it,
    # even with a client still configured (org setting auth_<p>_enabled).
    try:
        from neo.core import org_config as _oc
        if _oc.get(f"auth_{provider}_enabled",
                   db=getattr(request.app.state, "store", None)) is False:
            return HTMLResponse(f"{html.escape(provider.title())} sign-in is turned off "
                                "for this organization.", status_code=404)
    except Exception:  # noqa: BLE001 — unreadable settings: today's behaviour
        pass
    oauth = request.app.state.oauth
    client = oauth.create_client(provider)
    redirect_uri = request.url_for("provider_callback", provider=provider)
    extra = _provider_login_params(request, provider)
    await _oauth_state.trim_pending(request, provider)
    return await client.authorize_redirect(request, str(redirect_uri), **extra)


# --- staying signed in ---------------------------------------------------------
#
# Origin: users on a phone were made to sign in again and again.
# The server never ended those sessions (the signed cookie lasts 14
# days, slides on every response, and its secret had not changed); the phone
# arrived WITHOUT a usable cookie. Every one of those bounces then cost a full
# Microsoft account-picker round trip, because every Microsoft sign-in forced
# prompt=select_account — even though Microsoft's own session on the phone was
# still alive and could have answered silently.
#
# The fix has two halves:
#   * a long-lived LOGIN HINT cookie, written at sign-in, naming only the
#     provider + email used. It is not a credential: it cannot sign anyone in,
#     it only tells /login which provider to try silently and which account to
#     pre-fill. Signed so a tampered value is ignored. Cleared by an explicit
#     sign-out, so "Sign out" still lands on the sign-in page.
#   * /login, for a SIGNED-OUT browser with a Microsoft hint, goes straight to
#     Microsoft with prompt=none + login_hint. Microsoft answers without UI if
#     its session is alive (~1s, no tap); if it needs the user it returns
#     error=login_required / interaction_required / consent_required, and the
#     callback re-runs the sign-in INTERACTIVELY (hint pre-filled, no picker).
#     It never retries silently from a failed silent attempt, so it cannot loop.
#   * The account picker stays for the case it was added for: a browser that
#     is ALREADY signed in choosing an additional account (AccountMenu's "Add
#     account" -> /login -> Microsoft button), or an explicit ?pick=1.

LOGIN_HINT_COOKIE = "neo_login_hint"
LOGIN_HINT_MAX_AGE = 400 * 24 * 60 * 60   # browsers cap cookie lifetime at 400d
_LOGIN_HINT_SALT = "neo-login-hint-v1"
_SILENT_PROVIDERS = ("microsoft",)
# Microsoft's "the user has to do something" answers to prompt=none.
_SILENT_RETRY_ERRORS = {
    "login_required", "interaction_required", "consent_required",
    "account_selection_required",
}


def _hint_serializer():
    secret = os.environ.get("VULCAN_SESSION_SECRET") or ""
    if not secret:
        return None
    from itsdangerous import URLSafeSerializer
    return URLSafeSerializer(secret, salt=_LOGIN_HINT_SALT)


def make_login_hint(provider: str, email: str) -> str | None:
    ser = _hint_serializer()
    if ser is None or not provider or not email:
        return None
    return ser.dumps({"p": provider, "e": email.strip().lower()})


def read_login_hint(request: Request) -> dict[str, str] | None:
    """The {provider, email} this browser last signed in with, or None."""
    raw = request.cookies.get(LOGIN_HINT_COOKIE)
    ser = _hint_serializer()
    if not raw or ser is None:
        return None
    try:
        data = ser.loads(raw)
    except Exception:  # noqa: BLE001 — tampered / old secret: no hint
        return None
    if not isinstance(data, dict):
        return None
    p, e = str(data.get("p") or ""), str(data.get("e") or "")
    if p not in ("google", "microsoft") or "@" not in e:
        return None
    return {"provider": p, "email": e}


def set_login_hint(response, provider: str, email: str) -> None:
    val = make_login_hint(provider, email)
    if val:
        response.set_cookie(
            LOGIN_HINT_COOKIE, val, max_age=LOGIN_HINT_MAX_AGE, path="/",
            secure=True, httponly=True, samesite="lax",
        )


# iOS HOME-SCREEN APP (the case the cookie fix alone does not
# cover). The session_401 log showed an
# iPhone cold-launching the app with ZERO cookies — not even neo_login_hint —
# while the app's service worker (origin storage) survived. So a cookie can't
# be the only memory of who signed in here. The SPA keeps the same
# {provider, email} in localStorage and, on a 401, comes to
# /login?login_hint=<email>. That value is UNTRUSTED and only ever used as
# Microsoft's login_hint: Microsoft still decides who is signed in, so a wrong
# or foreign address costs at most a Microsoft prompt, never a session.
_HINT_EMAIL_RE = re.compile(r"^[^@\s<>\"'&?#/]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,}$")


def _query_login_hint(request: Request) -> dict[str, str] | None:
    raw = (request.query_params.get("login_hint") or "").strip().lower()
    if not raw or not _HINT_EMAIL_RE.match(raw):
        return None
    return {"provider": "microsoft", "email": raw, "from_query": "1"}


def effective_login_hint(request: Request) -> dict[str, str] | None:
    """The signed cookie hint, else the SPA's localStorage copy (query)."""
    return read_login_hint(request) or _query_login_hint(request)


def _hint_query(hint: dict[str, str] | None) -> str:
    """Carry a query-borne hint to the next hop (the cookie carries itself)."""
    if hint and hint.get("from_query"):
        from urllib.parse import quote
        return "&login_hint=" + quote(hint["email"], safe="@")
    return ""


def _silent_relogin_target(request: Request) -> str | None:
    """Where /login should send a signed-out browser instead of rendering.

    None (render the page) when: someone is already signed in (that is the
    "Add account" path), the visit is the fallback from a failed silent try
    or an explicit sign-out / ?manual=1, an error is being shown, or there is
    no usable Microsoft hint.
    """
    q = request.query_params
    if any(q.get(k) for k in ("manual", "reset", "error", "pick")):
        return None
    if _user_from_session(request):
        return None
    hint = effective_login_hint(request)
    if not hint or hint["provider"] not in _SILENT_PROVIDERS:
        return None
    try:
        from .org_config import sign_in_methods
        methods = sign_in_methods(getattr(request.app.state, "store", None))
        if not methods.get(hint["provider"]):
            return None
    except Exception:  # noqa: BLE001
        if not provider_configured(hint["provider"]):
            return None
    return f"/auth/{hint['provider']}/login?silent=1" + _hint_query(hint)


def _provider_login_params(request: Request, provider: str) -> dict[str, str]:
    """Extra authorize params for this sign-in attempt (see block above)."""
    if provider != "microsoft":
        return {}
    q = request.query_params
    hint = effective_login_hint(request)
    adding = bool(_user_from_session(request)) or q.get("pick") == "1"
    if adding or not hint or hint["provider"] != "microsoft":
        # Choosing an account (everyday vs admin, or a first sign-in on this
        # browser): the picker is the point.
        return {"prompt": "select_account"}
    if q.get("silent") == "1":
        # The callback only converts a "needs the user" error into an
        # interactive retry when THIS flag is set, so an interactive attempt
        # can never bounce back into another one.
        request.session["silent_relogin"] = provider
        request.session["silent_relogin_hint"] = hint["email"] if hint.get("from_query") else ""
        return {"prompt": "none", "login_hint": hint["email"]}
    return {"login_hint": hint["email"]}


@router.get("/auth/google/connect/{slug}", name="google_connect_start")
async def google_connect_start(request: Request, slug: str):
    """Start linking a SECONDARY Google identity (see GOOGLE_CONNECT_TARGETS).

    An already-authenticated the web app session is the floor, not the whole gate:
    for a PER-USER target the live session IS the authorization (we don't, and
    can't, allow-list the personal account being linked), but an ORG target
    writes a credential the whole deployment shares and needs a super admin on
    top (_connect_target_is_org_scoped). Requests the target's real API scopes
    with offline access + forced consent, reusing the login callback's
    redirect URI.
    """
    user = _user_from_session(request)
    if not user:
        return RedirectResponse("/login", status_code=302)
    cfg = GOOGLE_CONNECT_TARGETS.get(slug)
    if cfg is None:
        return HTMLResponse(f"Unknown Google connect target: {html.escape(slug)}", status_code=404)

    requester = (user.get("email") or "").strip().lower()
    if _connect_target_is_org_scoped(cfg) and not _connect_requester_may_use_org_slot(
        request, requester
    ):
        # Refuse HERE, before Google is ever involved: sending someone through
        # a consent screen we are going to reject on the way back teaches them
        # the connection worked and leaves a live grant on their account.
        log.warning(
            "google_connect: %s refused org target %s (not a super admin)",
            requester or "(anonymous)", slug,
        )
        return _connect_denied_page(cfg.get("display_name") or slug)

    oauth = request.app.state.oauth
    client = oauth.create_client("google")
    # Reuse the login callback URI (already registered with Google); the
    # session key below tells the callback this is a connect, not a login.
    redirect_uri = request.url_for("provider_callback", provider="google")
    # Pin WHO started this at START time, not callback time. For a per-user
    # target it decides WHOSE namespace the token lands in; for an org target
    # it is the identity the callback re-checks the super-admin role against.
    # Reading the session user again in the callback would be a second chance
    # to get it wrong (an account switch mid-flow, a stale cookie); carrying
    # it in the connect state means the token can only ever be written for,
    # and on the authority of, the person who began the handshake.
    connect_state: dict[str, Any] = {"slug": slug, "user": requester}
    if cfg.get("per_user"):
        scopes = _google_personal_scopes(cfg, request.query_params.get("scopes"))
    else:
        scopes = list(cfg["scopes"])
    request.session["google_connect"] = connect_state
    extra = {
        "scope": " ".join(scopes),
        "access_type": "offline",   # ask for a refresh token
        # consent: force a fresh refresh token every time. select_account:
        # ALWAYS show Google's account picker -- with
        # consent alone, a phone signed in to one Google silently bound THAT
        # account, so a member could never reach their second address.
        "prompt": "consent select_account",
    }
    if cfg.get("expected_account"):
        extra["login_hint"] = cfg["expected_account"]
    else:
        # The CONNECT_CARD's named address: pre-select it at
        # Google and remember it, so the callback can say "you picked X, this
        # card is for Y" rather than silently binding whichever account the
        # phone happened to be signed in to. Untrusted input: only ever a
        # hint to Google plus a comparison, never an authorization.
        hint = _connect_login_hint(request.query_params.get("login_hint"))
        if hint:
            extra["login_hint"] = hint
            connect_state["hint"] = hint
            request.session["google_connect"] = connect_state
    await _oauth_state.trim_pending(request, "google")
    resp = await client.authorize_redirect(request, str(redirect_uri), **extra)
    # Tie this connect to ITS OAuth state (server-side, no cookie bytes), so
    # two tabs started for different targets each finish as their own. The
    # single ``google_connect`` slot stays as the newest attempt's record.
    state = _oauth_state.state_from_redirect(resp)
    if state:
        connect_state["state"] = state
        request.session["google_connect"] = connect_state
        await _oauth_state.remember_connect(request, state, connect_state)
    return resp


_HINT_RE = re.compile(r"^[^\s@<>\"']{1,64}@[^\s@<>\"']{1,190}\.[^\s@<>\"']{2,}$")


def _connect_login_hint(raw: str | None) -> str:
    """A plausible email from ``?login_hint=``, else "" (never raises)."""
    val = (raw or "").strip().lower()
    return val if _HINT_RE.match(val) else ""


def _google_says_unverified(userinfo: dict) -> bool:
    """Google says so when nobody has proved they read this address's mail."""
    return str(userinfo.get("email_verified", True)).lower() != "true"


async def _handle_google_connect(
    request: Request, connect: dict[str, Any], token: dict[str, Any],
):
    """Callback tail for the secondary-identity connect flow.

    Verifies the consenting account matches the target (so a stray
    work-account sign-in can't clobber the personal slot), that a refresh
    token came back, then persists to the row's own credential file and
    bounces back to the dashboard with a flash.
    """
    session_user = _user_from_session(request)
    if not session_user:
        # The linking session evaporated — treat as unauthenticated.
        return RedirectResponse("/login", status_code=302)
    if not request.scope.get(_connect_confirm.CONFIRMED):
        # connect_confirm.py asks first. Reaching this line unasked means the
        # two disagreed about what this callback is: store nothing.
        log.error("google_connect: callback reached unconfirmed")
        return HTMLResponse("Nothing was connected. Please start again from Neo.", status_code=400)
    slug = connect.get("slug")
    cfg = GOOGLE_CONNECT_TARGETS.get(slug)
    if cfg is None:
        return HTMLResponse("Unknown Google connect target", status_code=400)

    def _finish_err(message: str):
        # In-flow error page (the popup/sheet the user is LOOKING at), not a
        # bounce to the legacy /integrations dashboard nobody should see.
        # ``message`` is a plain string the caller already built (may embed
        # a Google-supplied email) — escape it here, once, for every caller.
        return render_finish_page(
            ok=False,
            title="Connection failed — Neo",
            heading="Connection didn't finish",
            body_html=f"<p>{html.escape(message)}</p>",
            retry_href=f"/auth/google/connect/{slug}",
            back_href="/app",
            status_code=400,
        )

    # Re-check the ORG gate at WRITE time, not just at start time. The start
    # check stops the common case before Google is involved; this one is what
    # actually protects the credential, because this is the line that writes
    # it. A ``google_connect`` key can outlive the authority that set it — a
    # handshake begun before a demotion, a tab left open across a role change
    # — and the callback is reachable on its own. Same helper, so the two
    # answers cannot disagree; fail closed.
    if _connect_target_is_org_scoped(cfg):
        starter = (connect.get("user") or "").strip().lower()
        live = (session_user.get("email") or "").strip().lower()
        # An in-flight connect from before this field existed carries no
        # starter; the live session is then the only identity we have.
        actor = starter or live
        if starter and live and starter != live:
            log.warning(
                "google_connect: %s started org target %s but %s finished it",
                starter, slug, live,
            )
            return _finish_err(
                "You signed into Neo as a different person part-way through "
                "this connection. Nothing was changed — start it again."
            )
        if not _connect_requester_may_use_org_slot(request, actor):
            log.warning(
                "google_connect: %s refused org target %s at callback "
                "(not a super admin)", actor or "(unknown)", slug,
            )
            return _finish_err(
                f"{(cfg.get('display_name') or slug)} is a shared, org-wide "
                "connection, so only a super admin can repoint it. Nothing "
                "was changed."
            )

    userinfo = token.get("userinfo") or token.get("id_token_claims") or {}
    connected_email = (userinfo.get("email") or "").strip().lower()
    expected = (cfg.get("expected_account") or "").strip().lower()
    if _google_says_unverified(userinfo):
        return _finish_err("Google has not confirmed that this address is yours. "
                           "Confirm it with Google, then connect again.")
    if expected and connected_email != expected:
        return _finish_err(
            f"Signed in as {connected_email or 'an unknown account'}, but this "
            f"connection expects {expected}. Nothing was changed — try again "
            f"and choose {expected}."
        )

    hint = (connect.get("hint") or "").strip().lower()
    if hint and not expected and connected_email != hint:
        # The card named one account and Google came back with another.
        # Nothing is written: say both addresses and offer both ways forward.
        log.warning("google_connect: %s asked for %s, Google returned %s (not bound)",
                    slug, hint, connected_email or "(none)")
        start = f"/auth/google/connect/{quote(str(slug), safe='')}"
        anyway = (
            f' <a href="{html.escape(start)}">Connect '
            f"{html.escape(connected_email)} instead</a>."
            if connected_email else ""
        )
        return render_finish_page(
            ok=False,
            title="Different account — Neo",
            heading="That's a different Google account",
            body_html=(
                f"<p>You signed in to Google as <code>{html.escape(connected_email or 'an unknown account')}</code>, "
                f"but this connection is for <code>{html.escape(hint)}</code>. Nothing was "
                f"connected.</p><p>Try again and choose {html.escape(hint)}.{anyway}</p>"
            ),
            retry_href=f"{start}?login_hint={quote(hint, safe='@')}",
            back_href="/app",
            status_code=409,
        )

    if not token.get("refresh_token"):
        return _finish_err(
            "Google didn't return a refresh token. Try again and be sure to "
            "approve the consent screen (offline access)."
        )

    per_user = bool(cfg.get("per_user"))
    # Whose namespace? The email pinned when the handshake STARTED, falling
    # back to the live session only if an older in-flight connect predates
    # that field. Refuse rather than guess: writing someone else's Google
    # token into a namespace is the one failure this flow must not have.
    owner_email = (connect.get("user") or "").strip().lower()
    if per_user and not owner_email:
        owner_email = (session_user.get("email") or "").strip().lower()
    if per_user and not owner_email:
        return _finish_err(
            "Couldn't tell which Neo account to attach this to. Sign in "
            "again and retry the connection."
        )

    try:
        if per_user:
            _persist_google_personal_token(
                slug, token, connected_email, owner_email,
            )
        else:
            _persist_google_connect_token(slug, token, connected_email)
    except Exception:
        log.exception("google_connect persist failed slug=%s", slug)
        return _finish_err("Saving the token failed — check the web app logs.")

    request.session["integrations_flash"] = {
        "level": "ok",
        "slug": slug,
        "message": (
            f"Connected {connected_email} to your Neo account."
            if per_user
            else f"Connected {connected_email} with calendar access."
        ),
    }
    # If Neo asked for this reconnect from inside a task (connect card),
    # auto-reply into that task so the work resumes without the requester typing
    # "reconnected, continue" himself.
    try:
        from .tasks import notify_connection_restored
        await asyncio.to_thread(notify_connection_restored,
            request.app, slug=slug,
            display_name=cfg.get("display_name") or slug,
            account=connected_email,
        )
    except Exception:  # noqa: BLE001 — never block the OAuth redirect
        log.warning("reconnect-notify failed slug=%s", slug, exc_info=True)
    # Finish page, NOT the legacy /integrations dashboard (a user landed there
    # after OAuth — wrong surface, broken counters). Mirrors the
    # salesforce/slack pattern: postMessage so an open ConnectCard flips to ✓,
    # close the popup, and offer the NEW app page as the fallback.
    return render_finish_page(
        ok=True,
        title="Connected — Neo",
        heading="Connected ✓",
        body_html=(
            f"<p><code>{html.escape(connected_email)}</code> is linked. Neo picks up "
            "any task that was waiting on this connection automatically.</p>"
        ),
        slug=slug,
        back_href="/app",
    )


@router.get("/auth/{provider}/callback", name="provider_callback")
async def provider_callback(request: Request, provider: str):
    if provider not in ("google", "microsoft"):
        # Every other /auth/<slug>/callback belongs to a kind="oauth" app
        # record (the generic engine 404s an unknown slug itself).
        from .app_auth import callback as _app_callback  # noqa: WPS433
        return await _app_callback(request, provider)

    # A SILENT sign-in Microsoft couldn't complete without the user: run it
    # again interactively (hint pre-filled, no picker). Never silent again
    # from here, so this cannot loop.
    was_silent = request.session.pop("silent_relogin", None) == provider
    q_hint = request.session.pop("silent_relogin_hint", "") or ""
    # iOS app sign-in running in the native auth sheet (native_auth_start).
    native_nonce = request.session.pop(_native_auth.HANDOFF_KEY, None)
    err = (request.query_params.get("error") or "").strip()
    if was_silent and err in _SILENT_RETRY_ERRORS:
        if native_nonce:
            request.session[_native_auth.HANDOFF_KEY] = native_nonce
        log.info("silent_relogin_needs_user provider=%s err=%s", provider, err)
        carry = _hint_query({"email": q_hint, "from_query": "1"}) if q_hint else ""
        return RedirectResponse(f"/auth/{provider}/login?interactive=1{carry}",
                                status_code=302)
    if was_silent and err:
        # Any other refusal of a silent try: show the sign-in page, and don't
        # auto-redirect from it (that would just repeat the refusal).
        log.info("silent_relogin_refused provider=%s err=%s", provider, err)
        return RedirectResponse("/login?manual=1", status_code=302)

    oauth = request.app.state.oauth
    client = oauth.create_client(provider)
    if provider == "microsoft":
        # A secret rotated via the SECRET_CARD is live on the next sign-in;
        # the registry captured whatever was current at boot.
        from neo.core.ms_app_secret import client_secret as _ms_secret
        # Only overwrite with a real value: no rotated secret means keep the
        # boot-time one (and never read an attribute a client may not carry).
        _fresh = _ms_secret()
        if _fresh:
            client.client_secret = _fresh

    try:
        token = await client.authorize_access_token(request)
    except Exception as e:  # pragma: no cover — Authlib raises many shapes
        log.warning("oauth_callback_failed provider=%s err=%s", provider, e)
        if type(e).__name__ == "MismatchingStateError":
            # The state is unknown to this browser: a forged or reused link,
            # or an attempt pushed out by newer ones (only the newest few
            # pending sign-ins are kept). Refused either way; say what to do.
            return HTMLResponse(
                "This sign-in link is no longer valid: it was already used, "
                "expired, or was replaced by a newer attempt. Nothing was "
                'changed. <a href="/login">Please start again</a>.',
                status_code=400,
            )
        return HTMLResponse(
            f"OAuth handshake failed: {html.escape(str(e))}", status_code=400,
        )

    # SECONDARY-IDENTITY connect flow (e.g. linking a personal calendar):
    # branch BEFORE the login allow-list gate, since the linked personal
    # account is deliberately not on VULCAN_ALLOWED_EMAILS. The existing
    # primary session is what authorizes the link.
    google_connect = await _oauth_state.take_connect(
        request, request.query_params.get("state")) if provider == "google" else None
    slot = request.session.get("google_connect")
    returned_state = request.query_params.get("state")
    if isinstance(slot, dict) and slot.get("state") and slot.get("state") != returned_state:
        # The slot belongs to ANOTHER attempt (an abandoned or newer connect).
        # What this callback does is decided by its own state: its per-state
        # record if it has one, else a plain sign-in. The slot is left for its
        # own attempt and never lends its target to this one.
        pass
    elif google_connect is None or (isinstance(slot, dict)
                                    and slot.get("state") == returned_state):
        # No per-state record and a slot with no state (a connect begun before
        # per-state records existed): the single slot, as ever. A slot that is
        # THIS attempt's is cleared; never a newer tab's.
        slot = request.session.pop("google_connect", None)
        google_connect = google_connect or slot
    if provider == "google" and google_connect:
        return await _handle_google_connect(request, google_connect, token)

    # Authlib normalizes the OIDC ID token into token["userinfo"]; some
    # providers also return a parallel "user" claim. Fall back through the
    # likely keys so we don't lose the email on a provider quirk.
    userinfo = (
        token.get("userinfo")
        or token.get("id_token_claims")
        or {}
    )
    # Microsoft Entra ID work/school accounts return the email-shaped
    # identifier in `preferred_username` (and `upn`), NOT in `email` —
    # the OIDC `email` claim is null for work accounts. Fall back through
    # the Microsoft-specific claims so the allowlist check actually has
    # something to compare. Without this, a first Microsoft login fails
    # with "no email returned".
    email = (
        (userinfo.get("email") or "").strip().lower()
        or (userinfo.get("preferred_username") or "").strip().lower()
        or (userinfo.get("upn") or "").strip().lower()
    )

    if provider == "google" and _google_says_unverified(userinfo):
        log.warning("oauth_email_unverified provider=google")
        return _templates(request).TemplateResponse(
            request, "forbidden.html",
            {"email": email or "(no email returned)", "provider": provider},
            status_code=403)

    # Identity above is a claim from ANY Entra
    # tenant when sign-in runs against "common" -- a tenant someone else
    # administers can mint preferred_username=<our user>. When the org pinned
    # its directory, a token from any other tenant names nobody here.
    if provider == "microsoft":
        pinned = _ms_pinned_tids(client)
        if pinned is not None:
            tid = str(userinfo.get("tid") or "").strip().lower()
            if not tid or tid not in pinned:
                log.warning("oauth_tenant_denied provider=microsoft tid=%s", tid or "(none)")
                templates = _templates(request)
                return templates.TemplateResponse(
                    request,
                    "forbidden.html",
                    {"email": email or "(no email returned)", "provider": provider},
                    status_code=403,
                )

    # Access gate. Env allowlist first (byte-identical to before), THEN the
    # DB-backed org rules (additive): open-registration toggle, invited member,
    # or an enabled org domain. Managed from the Organization settings page.
    allowed = await run_in_threadpool(is_email_allowed_multi, email)
    if not allowed:
        try:
            allowed = await run_in_threadpool(
                request.app.state.store.email_allowed_by_db, email)
        except Exception:
            log.exception("db access check failed (treating as denied)")
    if allowed and await _account_deleted_async(request, email):
        allowed = False
    if not allowed:
        log.info("oauth_email_denied provider=%s email=%s", provider, email)
        templates = _templates(request)
        return templates.TemplateResponse(
            request,
            "forbidden.html",
            {"email": email or "(no email returned)", "provider": provider},
            status_code=403,
        )

    # No pinned directory: the one that signed must own the address's domain.
    if provider == "microsoft" and pinned is None:
        from .. import ms_tenant as _ms_tenant  # noqa: WPS433
        tid = str(userinfo.get("tid") or "").strip().lower()
        try:
            speaks = await run_in_threadpool(_ms_tenant.may_speak_for, tid, email)
        except _ms_tenant.Unknown as e:
            log.warning("oauth_tenant_unknown provider=microsoft err=%s", e)
            return HTMLResponse(
                "Neo could not check with Microsoft which organization owns this "
                "email address, so nobody was signed in. "
                '<a href="/login?manual=1">Please try again</a>. If it keeps '
                "happening, an admin can set your Microsoft tenant in Neo's "
                "sign-in settings.", status_code=503)
        if not speaks:
            log.warning("oauth_tenant_denied provider=microsoft tid=%s (not the "
                        "owner of the email's domain)", tid or "(none)")
            return _templates(request).TemplateResponse(
                request, "forbidden.html",
                {"email": email, "provider": provider}, status_code=403)

    # multi-tenant-DESIGN §2: behind VULCAN_MULTI_USER, upsert a users row and
    # carry its id + role in the session. With the flag OFF, upsert_user is NEVER
    # called, user_id/role stay None, and the session dict gains only inert keys
    # that no OFF-path code reads — byte-identical to today.
    user_name = userinfo.get("name") or email
    signed_in = {
        "email": email,
        "name": user_name,
        "provider": provider,
        "user_id": None,
        "role": None,
    }
    if multi_user_enabled():
        # One person = one user: a login address linked to a
        # person signs in AS that person; a new address that looks like an
        # existing person gets a link step instead of a silent second row.
        try:
            store = request.app.state.store
            # an UPSERT takes the state.db write lock: in the pool, so a
            # sign-in never parks the event loop behind another writer
            decided = await run_in_threadpool(
                _identity_link.resolve_login, store, request.session,
                email, user_name, provider)
        except Exception:
            log.exception("resolve_login failed (falling back to a plain upsert)")
            decided = None
            try:
                row = await run_in_threadpool(store.upsert_user, email, user_name, provider)
                signed_in["user_id"] = row.get("id")
                signed_in["role"] = row.get("role")
            except Exception:
                log.exception("upsert_user failed (login still succeeded)")
        if decided and decided.get("action") == "link_required":
            if native_nonce:
                request.session[_identity_link.PENDING_KEY]["native_nonce"] = native_nonce
            return RedirectResponse("/auth/link", status_code=302)
        if decided:
            signed_in = decided["user"]
        elif await _account_deleted_async(request, email):
            return RedirectResponse("/login?manual=1", status_code=302)
    await run_in_threadpool(_refuse_removed, request, signed_in["email"])
    if not native_nonce:
        await run_in_threadpool(_establish_session, request, signed_in)
    log.info("oauth_email_allowed provider=%s email=%s", provider, email)

    # Microsoft login is dual-purpose: it gates the web app access AND mints the
    # delegated Graph token that neo.domain.ms_graph.GraphClient uses for
    # SharePoint/OneDrive/Mail/Teams work. Persist the access+refresh
    # tokens to the credentials dir so the Slack channel can pick them up on its
    # next run. Failures here are isolated — the user is still logged in
    # to the web app even if the Graph persist hits a filesystem error.
    if provider == "microsoft":
        try:
            # email routes admin identities (m365_admin_emails) to a separate token
            # slot so they don't clobber the everyday Graph token.
            # Non-admin emails land in their per-user connection namespace
            # (primary user → legacy flat ms_graph_token.json, unchanged).
            _persist_ms_graph_token(token, email)
        except Exception:
            log.exception("ms_graph_persist failed (login still succeeded)")
        else:
            # A fresh Microsoft sign-in IS the fix for a broken ms_graph
            # token — auto-resume any task whose recent connect card asked
            # for it (the 48h card scan makes routine logins a no-op).
            try:
                from .tasks import notify_connection_restored
                await asyncio.to_thread(notify_connection_restored,
                    request.app, slug="ms_graph",
                    display_name="Microsoft 365", account=email)
            except Exception:  # noqa: BLE001
                log.warning("ms_graph reconnect-notify failed", exc_info=True)
    elif provider == "google":
        try:
            # P2b: persist the Google token into the logged-in user's
            # namespace. No-op for the primary user (byte-identical to
            # today); non-primary users get users/<email>/oauth_tokens.json.
            _persist_google_token(token, email,
                                  person=signed_in.get("email") or email)
        except Exception:
            log.exception("google_persist failed (login still succeeded)")
        else:
            # A login-only token restores nothing, so it must not announce
            # "Google reconnected" into a waiting task.
            from neo.core.integrations_registry import is_login_only_token
            if not is_login_only_token(token):
                try:
                    from .tasks import notify_connection_restored
                    await asyncio.to_thread(notify_connection_restored,
                        request.app, slug="google_primary",
                        display_name="Google", account=email)
                except Exception:  # noqa: BLE001
                    log.warning("google reconnect-notify failed", exc_info=True)

    # iOS app: hand the sign-in to the app's WebView instead of signing in the
    # auth sheet's own cookie jar.
    if native_nonce:
        return _hand_to_app(request, signed_in, native_nonce)

    # Land on the deep link that sent the user to sign-in, when there is one;
    # otherwise the new React app (the canonical UI), not the legacy Jinja /tasks.
    nxt = safe_next(request.session.pop("post_login_next", None))
    resp = RedirectResponse(nxt or "/app/", status_code=302)
    set_login_hint(resp, provider, email)
    return resp


def _revoke_app_tokens(*emails: str | None) -> None:
    """Cut off already-minted app-UI capability tokens for these identities.

    Those tokens live on the app's OWN origin and are checked against
    ``org_apps.can_view`` + this cutoff on every request (never against
    Neo's session cookie — that cookie is deliberately unreachable there).
    Without this, signing out of Neo left a tab that already had an app
    open fully working for up to the token's 12h max age, which read as a
    public-access bug when it was really a capability URL
    outliving the session that minted it.
    """
    wanted = {str(e).strip().lower() for e in emails if e}
    if not wanted:
        return
    try:
        from neo.domain import org_apps  # noqa: WPS433
        for email in wanted:
            org_apps.revoke_app_tokens(email)
    except Exception:  # noqa: BLE001 — logout must never fail because of this
        log.warning("app-token revocation on logout failed", exc_info=True)


def _end_sessions(request: Request, email: str | None = None) -> None:
    """End this browser's sign-in on the server (one person's, or everyone
    signed in here), so a copy of its cookie stops working too. Other
    browsers and devices keep theirs."""
    from neo.core import web_sessions
    from neo.web.session_guard import session_sids
    try:
        web_sessions.end(getattr(request.app.state, "store", None),
                         session_sids(request.session, email))
    except Exception:  # noqa: BLE001 - the browser is still signed out
        log.error("sign-out could not be recorded; refused only until restart",
                  exc_info=True)


@router.api_route("/logout", methods=["GET", "POST"])
def logout(request: Request):
    user = request.session.get("user")
    roster = request.session.get("accounts") or []
    _revoke_app_tokens(
        (user or {}).get("email") if isinstance(user, dict) else None,
        *[(a or {}).get("email") for a in roster if isinstance(a, dict)],
    )
    _end_sessions(request)
    request.session.clear()
    # An explicit sign-out must not silently sign the user back in.
    # ?next= (validated same-origin): "Switch account" on the attachment
    # page signs out, then lands back on the file after the new sign-in.
    nxt = safe_next(request.query_params.get("next"))
    if nxt:
        from urllib.parse import quote as _q
        resp = RedirectResponse("/login?next=" + _q(nxt, safe=""), status_code=302)
    else:
        resp = RedirectResponse("/login", status_code=302)
    resp.delete_cookie(LOGIN_HINT_COOKIE, path="/")
    return resp

@router.post("/auth/switch")
async def auth_switch(request: Request):
    """Switch the ACTIVE account to another identity already signed in on
    this browser (no re-auth — the roster was each authenticated here)."""
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    email = str((payload or {}).get("email") or "").strip().lower()
    roster = [a for a in (request.session.get("accounts") or [])
              if isinstance(a, dict) and a.get("email")]
    match = next((a for a in roster if a["email"].lower() == email), None)
    if not match:
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=404)
    request.session["user"] = dict(match)
    return JSONResponse({"ok": True, "active": email})


@router.post("/auth/logout-one")
async def auth_logout_one(request: Request):
    """Sign out ONE identity from the roster. If it was active, the next
    roster entry becomes active; an empty roster clears the session."""
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    email = str((payload or {}).get("email") or "").strip().lower()
    roster = [a for a in (request.session.get("accounts") or [])
              if isinstance(a, dict) and a.get("email")]
    # Only an identity THIS session holds may be signed out.
    # Unauthenticated, the body's email let anyone revoke anybody's app-UI
    # tokens.
    held = {a["email"].lower() for a in roster}
    active_email = str((request.session.get("user") or {}).get("email") or "").lower()
    if active_email:
        held.add(active_email)
    if not email or email not in held:
        return JSONResponse({"error": "not_signed_in_as_that_email"}, status_code=403)
    _revoke_app_tokens(email)
    await run_in_threadpool(_end_sessions, request, email)
    remaining = [a for a in roster if a["email"].lower() != email]
    request.session["accounts"] = remaining
    active = (request.session.get("user") or {}).get("email", "").lower()
    if active == email:
        if remaining:
            request.session["user"] = dict(remaining[-1])
        else:
            request.session.clear()
            return JSONResponse({"ok": True, "active": None})
    return JSONResponse({"ok": True, "active": (request.session.get("user") or {}).get("email")})

