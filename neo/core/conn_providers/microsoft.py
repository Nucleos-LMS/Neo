"""Microsoft 365 (Entra ID + Graph) as a connection provider.

Org facts resolve settings-first, then EXACTLY the sources the install used
before this module existed (``neo/web/auth.py`` build_oauth, the ms_graph
refresh form, ``neo/core/ms_app_secret.py``), so an install that never saves
the setup screen behaves byte-for-byte as before.
"""
from __future__ import annotations

import json

from . import ConfigField, OrgApp, Provider, Scope, creds_file, env, setting

_ID, _MAIL, _CAL, _CON, _FILES, _CHAT, _PEOPLE, _ADMIN = (
    "identity", "mail", "calendar", "contacts", "files", "chat", "people", "admin")

SCOPES: tuple[Scope, ...] = (
    Scope("openid", "Know who you are when you sign in", _ID),
    Scope("email", "See your email address", _ID),
    Scope("profile", "See your name and profile picture", _ID),
    Scope("offline_access", "Stay connected so you don't have to sign in again", _ID),
    Scope("User.Read", "See your name and profile picture", _ID),
    Scope("User.ReadBasic.All", "See the names and emails of people in your organization", _PEOPLE),
    Scope("User.ReadWrite.All", "Change profiles of people in your organization", _ADMIN,
          writes=True, sensitive=True),
    Scope("UserAuthenticationMethod.ReadWrite.All",
          "Manage sign-in methods for people in your organization", _ADMIN,
          writes=True, sensitive=True),
    Scope("Organization.Read.All", "See your organization's details", _ADMIN, sensitive=True),
    Scope("Mail.Read", "Read your email", _MAIL),
    Scope("Mail.ReadWrite", "Read, draft and organize your email", _MAIL, writes=True),
    Scope("Mail.Send", "Send email as you", _MAIL, writes=True),
    Scope("Contacts.Read", "See your contacts", _CON),
    Scope("Contacts.ReadWrite", "See and update your contacts", _CON, writes=True),
    Scope("Calendars.Read", "See your calendar", _CAL),
    Scope("Calendars.ReadWrite", "See your calendar and add or change events", _CAL, writes=True),
    Scope("Calendars.ReadWrite.Shared", "See and change calendars shared with you", _CAL,
          writes=True),
    Scope("Files.Read.All", "Read files you can open in OneDrive and SharePoint", _FILES),
    Scope("Files.ReadWrite.All", "Read and edit files you can open in OneDrive and SharePoint",
          _FILES, writes=True),
    Scope("Sites.Read.All", "Read SharePoint sites you can open", _FILES),
    Scope("Sites.ReadWrite.All", "Read and edit SharePoint sites you can open", _FILES,
          writes=True),
    Scope("Sites.FullControl.All", "Fully manage SharePoint sites you can open", _ADMIN,
          writes=True, sensitive=True),
    Scope("Group.ReadWrite.All", "See and manage groups and teams you can manage", _ADMIN,
          writes=True, sensitive=True),
    Scope("Group-Conversation.ReadWrite.All",
          "Read and post in group conversations in your organization", _ADMIN,
          writes=True, sensitive=True),
    Scope("GroupSettings.ReadWrite.All", "Change settings for groups in your organization",
          _ADMIN, writes=True, sensitive=True),
    Scope("Team.ReadBasic.All", "See the Teams you belong to", _CHAT),
    Scope("Channel.ReadBasic.All", "See channel names in your Teams", _CHAT),
    Scope("ChannelMessage.Read.All", "Read messages in your Teams channels", _CHAT),
    Scope("ChannelMessage.Send", "Post messages in your Teams channels", _CHAT, writes=True),
    Scope("ChannelMessage.ReadWrite", "Read and edit messages in your Teams channels", _CHAT,
          writes=True),
    Scope("Chat.Read", "Read your Teams chats", _CHAT),
    Scope("Chat.ReadWrite", "Read and send your Teams chats", _CHAT, writes=True),
    Scope("Chat.ReadWrite.All", "Read and send Teams chats across your organization", _ADMIN,
          writes=True, sensitive=True),
    Scope("TeamMember.Read.All", "See who is in your Teams", _CHAT),
    Scope("AppCatalog.Read.All", "See the apps in your organization's Teams app catalog",
          _ADMIN, sensitive=True),
    Scope("TeamsAppInstallation.ReadWriteForTeam", "Add apps to Teams you own", _ADMIN,
          writes=True, sensitive=True),
)

# A fresh org's ask: mail, calendar, files and chat. The live install's full
# list is NOT changed here (neo/web/auth.py MICROSOFT_GRAPH_SCOPES still
# decides what sign-in requests until slice 2 routes it through org settings).
DEFAULT_SCOPES: tuple[str, ...] = (
    "openid", "email", "profile", "offline_access", "User.Read",
    "Mail.ReadWrite", "Mail.Send", "Calendars.ReadWrite", "Contacts.ReadWrite",
    "Files.ReadWrite.All", "Chat.ReadWrite",
)


def _file_client() -> dict:
    blob = creds_file("m365_oauth_client.json")
    inner = blob.get("installed") or blob.get("web")
    return inner if isinstance(inner, dict) else blob


def _secret() -> str:
    # Vault "microsoft_app" -> rotated file -> MICROSOFT_CLIENT_SECRET ->
    # m365_oauth_client.json: the chain every Microsoft caller already uses.
    try:
        from neo.core.ms_app_secret import client_secret  # noqa: WPS433
        return client_secret() or ""
    except Exception:  # noqa: BLE001
        return env("MICROSOFT_CLIENT_SECRET")


def resolve(files: bool = True) -> tuple[OrgApp, str]:
    # The secret chain (ms_app_secret) has always ended at the client file,
    # sign-in included, so ``files`` only governs the client id.
    secret = _secret()
    cid, src = setting("oauth_microsoft_client_id"), "settings"
    if not cid:
        cid, src = env("MICROSOFT_CLIENT_ID"), "env"
    if not cid and files:
        cid, src = str(_file_client().get("client_id") or "").strip(), "file"
    tenant = (setting("oauth_microsoft_tenant") or env("MICROSOFT_TENANT_ID")
              or "common")
    return (OrgApp(provider="microsoft", client_id=cid, tenant=tenant,
                   has_secret=bool(secret), source=src if cid else "none"), secret)


def app_only(files: bool = True) -> tuple[str, str, str]:
    """(tenant, client_id, secret) for APP-ONLY Graph (client credentials:
    the support sweep, the echo@ mailbox, contacts migration).

    Org settings first, then the MICROSOFT_* env the install always read, then
    (``files=True``) the m365 client file per missing field. Unlike sign-in the
    tenant never falls back to 'common': client credentials need a real
    directory, so a missing tenant is '' and the caller refuses. The secret is
    the one chain every Microsoft caller uses (vault first). Never raises."""
    fc: dict = {}
    if files:
        path = env("M365_OAUTH_CLIENT_PATH")
        if path:
            try:
                with open(path) as fh:
                    raw = json.load(fh) or {}
                fc = raw if isinstance(raw, dict) else {}
            except (OSError, ValueError):
                fc = {}
        else:
            fc = _file_client()
    tenant = (setting("oauth_microsoft_tenant") or env("MICROSOFT_TENANT_ID")
              or str(fc.get("tenant_id") or "").strip())
    cid = (setting("oauth_microsoft_client_id") or env("MICROSOFT_CLIENT_ID")
           or str(fc.get("client_id") or "").strip())
    secret = _secret() or str(fc.get("client_secret") or "").strip()
    return tenant, cid, secret


def refresh(app: OrgApp, token: dict, _blob: dict, secret: str
            ) -> tuple[str, dict[str, str]]:
    """Same endpoint + form as integrations_registry._ms_graph_refresh_form:
    the token's own tenant/client first (the client that ISSUED a refresh
    token must redeem it), then the org app."""
    tenant = token.get("tenant_id") or app.tenant or "common"
    endpoint = PROVIDER.url("token", tenant)
    form = {
        "grant_type": "refresh_token",
        "refresh_token": str(token.get("refresh_token") or ""),
        "client_id": token.get("client_id") or app.client_id,
    }
    if secret:
        form["client_secret"] = secret
    return endpoint, form


PROVIDER = Provider(
    id="microsoft",
    display="Microsoft 365",
    auth_kind="oauth2",
    authorize_url="https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize",
    token_url="https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
    discovery_url="https://login.microsoftonline.com/{tenant}/v2.0/.well-known/openid-configuration",
    scopes=SCOPES,
    default_scopes=DEFAULT_SCOPES,
    slugs=("ms_graph",),
    config_fields=(
        ConfigField("oauth_microsoft_client_id", "Application (client) ID"),
        ConfigField("oauth_microsoft_tenant", "Directory (tenant) ID", required=False,
                    default="common",
                    help="Your tenant ID keeps sign-in to your organization only."),
        ConfigField("secret", "Client secret value", secret=True),
        ConfigField("oauth_microsoft_scopes", "Permissions to ask for", required=False,
                    help="Space-separated. Leave empty for the built-in list."),
    ),
    setup_steps=(
        "Azure Portal, App registrations, New registration. Supported account "
        "types: accounts in this organizational directory only.",
        "Redirect URI (Web): {redirect_uri}",
        "API permissions, Microsoft Graph, Delegated: add the permissions listed "
        "on this screen, then Grant admin consent.",
        "Certificates & secrets, New client secret. Paste the secret VALUE here.",
    ),
    console_url="https://portal.azure.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade",
    refresh=refresh,
    resolve=resolve,
    secret_name="microsoft_app",
)
