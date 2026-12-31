"""Authlib OAuth client registration for the web app.

Two providers in one app: Google OIDC + Microsoft 365 OIDC. The login page
lets the user pick. Either provider's callback resolves to an email that we
check against ``VULCAN_ALLOWED_EMAILS`` (comma-separated env var).

We deliberately register both clients even if only one set of credentials
is present in the environment — Authlib's ``OAuth`` registry is fine with
that, and the login page hides buttons whose provider isn't configured.
"""
from __future__ import annotations

import logging
import os

from authlib.integrations.starlette_client import OAuth


GOOGLE_DISCOVERY = "https://accounts.google.com/.well-known/openid-configuration"
# Microsoft's "common" tenant lets both work + personal MSAs sign in. The
# allowlist still guards us — only emails listed in VULCAN_ALLOWED_EMAILS
# actually receive a session cookie.
MICROSOFT_DISCOVERY_TEMPLATE = (
    "https://login.microsoftonline.com/{tenant}/v2.0/.well-known/openid-configuration"
)


# Microsoft Graph delegated scopes — covers identity, mail, calendar,
# SharePoint/OneDrive, and Teams. Curated to match the admin-consent list
# The owner granted in Azure (ms-graph-integration ticket). Kept well under the
# practical URL length limit; the 11108-char DelegationScope error last
# week came from accumulated bloat that we explicitly avoid here.
#
# offline_access is REQUIRED for refresh tokens — without it the Authlib
# callback gets only a 1-hour access token with no way to refresh, so
# GraphClient would die at first expiry instead of self-healing.
# NOTE: this list is kept as a SUPERSET of every scope the live
# ms_graph delegated token already carries, so a re-login is NON-DESTRUCTIVE.
# Microsoft v2 returns exactly the requested scopes — a minimal list would make
# re-auth silently DROP already-granted power scopes (Group.ReadWrite.All,
# Sites.FullControl.All, Chat.ReadWrite.All, …), breaking calendar/SharePoint/
# chat. Every scope here is already registered + admin-consented on the
# org's app registration, so re-requesting them can't AADSTS650053.
# When adding a genuinely NEW scope: grant + admin-consent it in Entra FIRST,
# then add it here — never the other way round.
MICROSOFT_GRAPH_SCOPES = " ".join([
    # identity / login
    "openid",
    "email",
    "profile",
    "offline_access",
    "User.Read",
    "User.ReadBasic.All",
    # user lifecycle: create / disable-delete / reset password / auth methods
    "User.ReadWrite.All",
    "UserAuthenticationMethod.ReadWrite.All",
    # licensing / directory read
    "Organization.Read.All",
    # mail
    "Mail.ReadWrite",
    "Mail.Send",
    # contacts (Google→O365 contacts migration). Per the header
    # rule: the owner must add Contacts.ReadWrite (delegated) to the Entra app
    # registration + grant admin consent BEFORE the web app restarts with this list —
    # an unconsented scope here blocks every Microsoft login in the tenant.
    "Contacts.ReadWrite",
    # calendar
    "Calendars.ReadWrite",
    "Calendars.ReadWrite.Shared",
    # SharePoint / OneDrive / files (FullControl already granted on the token)
    "Sites.FullControl.All",
    "Sites.ReadWrite.All",
    "Files.ReadWrite.All",
    # groups (already granted on the token — kept so re-login doesn't drop them)
    "Group.ReadWrite.All",
    "Group-Conversation.ReadWrite.All",
    "GroupSettings.ReadWrite.All",
    # Teams messaging + chat (read/write across a user's teams + all their chats)
    "Team.ReadBasic.All",
    "Channel.ReadBasic.All",
    "ChannelMessage.Send",
    "ChannelMessage.Read.All",
    "ChannelMessage.ReadWrite",
    "Chat.ReadWrite",
    "Chat.ReadWrite.All",
    "TeamMember.Read.All",
    # Teams app publish/install (added to Entra + admin-consented) —
    # lets tools/teams_install_all.py read the org app catalog + install Neo.
    # NB: these are DELEGATED scope names. The ".All" form of
    # TeamsAppInstallation.ReadWriteForTeam is the APPLICATION permission and
    # does NOT exist as a delegated scope — requesting it fails the whole login
    # with AADSTS650053. Delegated install works for teams the signed-in user
    # owns; broad org-wide install may need the app-only (.All) + a client-
    # credentials token instead.
    "AppCatalog.Read.All",
    "TeamsAppInstallation.ReadWriteForTeam",
])


def _ms_secret() -> str:
    from neo.core.ms_app_secret import client_secret
    return client_secret()


def microsoft_signin_scopes() -> str:
    """The Graph scope string sign-in requests.

    An org that saved ``oauth_microsoft_scopes`` (space-separated) gets that;
    otherwise this install's long-standing ``MICROSOFT_GRAPH_SCOPES``. The
    header rule above still binds an override: every scope must already be
    admin-consented on the org's app, or the whole login fails."""
    from neo.core.conn_providers import setting
    return setting("oauth_microsoft_scopes") or MICROSOFT_GRAPH_SCOPES


def build_oauth() -> OAuth:
    """Create an OAuth registry with google + microsoft clients registered.

    Which OAuth app each provider uses comes from ``conn_providers.signin_app``:
    the org's saved settings first, then the env vars this function always
    read. Missing credentials register a stub that will
    fail loudly on the first OAuth call rather than silently 500
    mid-handshake.
    """
    from neo.core import conn_providers as cp

    from .oauth_state_cache import OAuthStateCache
    # Pending-authorize state lives SERVER-side; the cookie keeps only a small
    # per-provider marker. Without this, each pending state carried the whole
    # authorize URL in Set-Cookie and nginx 502'd the redirect.
    oauth = OAuth(cache=OAuthStateCache())

    google = cp.signin_app("google")
    oauth.register(
        name="google",
        client_id=google.client_id,
        client_secret=cp.signin_secret("google"),
        server_metadata_url=GOOGLE_DISCOVERY,
        client_kwargs={"scope": "openid email profile"},
    )

    ms = cp.signin_app("microsoft")
    oauth.register(
        name="microsoft",
        client_id=ms.client_id,
        client_secret=cp.signin_secret("microsoft"),
        server_metadata_url=MICROSOFT_DISCOVERY_TEMPLATE.format(tenant=ms.tenant),
        # Full Graph scope set so the access_token persisted from the
        # callback can also be used by neo.domain.ms_graph.GraphClient for
        # SharePoint/OneDrive/Mail/Teams. Login-only ("openid email
        # profile") would return a token Graph rejects with 401 InvalidAud.
        client_kwargs={"scope": microsoft_signin_scopes()},
    )

    return oauth


def allowed_emails() -> set[str]:
    """Parse ``VULCAN_ALLOWED_EMAILS`` (comma-separated) into a lowercase set.

    Empty / unset = no one allowed, which is the safe default. The web app is a
    private tool — there is no "open registration" mode.
    """
    raw = os.environ.get("VULCAN_ALLOWED_EMAILS", "").strip()
    if not raw:
        return set()
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


def is_email_allowed(email: str | None) -> bool:
    if not email:
        return False
    return email.strip().lower() in allowed_emails()


def _was_removed(email: str) -> bool:
    """Did an admin remove this person, with no invite since? A database that
    cannot be read counts as yes: signing in can be tried again."""
    from .flags import multi_user_enabled
    if not multi_user_enabled():
        return False
    from neo.core import org_config, removed_members
    try:
        return removed_members.refused(org_config._db_path(None), email)
    except Exception:  # noqa: BLE001
        logging.getLogger("neo.web").exception("removed-member check failed")
        return True


def is_email_allowed_multi(email: str | None) -> bool:
    """Flag-aware allow check (multi-tenant-DESIGN §2).

    Flag OFF: IDENTICAL to ``is_email_allowed`` — ``VULCAN_ALLOWED_EMAILS`` is
    the sole gate (today's behavior, byte-for-byte). Flag ON: also accept any
    email whose domain is in ``VULCAN_ALLOWED_DOMAINS`` (else the
    ``allowed_email_domains`` org setting; empty by default),
    so teammates can self-onboard once the flag is deliberately turned on.

    Callers on the OFF path may keep calling ``is_email_allowed`` directly;
    the callback uses this wrapper so the only behavioral change is gated."""
    if not email:
        return False
    e = email.strip().lower()
    if _was_removed(e):
        return False
    if e in allowed_emails():
        return True
    # Import here so the module has no hard dependency on the flags module at
    # import time and so the OFF path never even reads the domain config.
    from .flags import multi_user_enabled, allowed_email_domains
    if not multi_user_enabled():
        return False
    domain = e.rsplit("@", 1)[-1] if "@" in e else ""
    if bool(domain) and domain in allowed_email_domains():
        return True
    # EXPLICIT INVITES trump domains: a personal-address
    # member deliberately added to the org (a teammate's gmail) is authorized by the
    # invite itself. Membership registry = the users table.
    try:
        import sqlite3
        from pathlib import Path
        try:  # the instance DB (configure()'d store, NEO_STATE_DB, NEO_DATA)
            from neo.core import org_config
            db = org_config._db_path(None)
        except Exception:  # noqa: BLE001
            from neo.core.paths import state_db_path
            db = Path(state_db_path())
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        row = conn.execute("SELECT 1 FROM users WHERE lower(email) = ?", (e,)).fetchone()
        conn.close()
        return row is not None
    except Exception:  # noqa: BLE001 — no registry, no entry
        return False


def provider_configured(provider: str) -> bool:
    """True iff both client_id + client_secret are set for ``provider``.

    The login page uses this to hide a button that would just bounce to a
    400 page if clicked.
    """
    if provider not in ("google", "microsoft"):
        return False
    from neo.core import conn_providers as cp
    return cp.signin_app(provider).configured
