"""Google Workspace / Gmail as a connection provider.

Org facts resolve settings-first, then the sources the install already used:
env ``GOOGLE_CLIENT_ID`` / ``GOOGLE_CLIENT_SECRET`` (sign-in,
``neo/web/auth.py``) and ``oauth_client.json`` in the creds dir (connect +
refresh, written by the setup wizard).
"""
from __future__ import annotations

from . import ConfigField, OrgApp, Provider, Scope, creds_file, env, setting, system_secret

_G = "https://www.googleapis.com/auth/"
_ID, _MAIL, _CAL, _CON, _FILES, _ADMIN, _OTHER = (
    "identity", "mail", "calendar", "contacts", "files", "admin", "other")

SCOPES: tuple[Scope, ...] = (
    Scope("openid", "Know who you are when you sign in", _ID),
    Scope("email", "See your email address", _ID),
    Scope("profile", "See your name and profile picture", _ID),
    Scope(_G + "userinfo.email", "See your email address", _ID),
    Scope(_G + "userinfo.profile", "See your name and profile picture", _ID),
    Scope(_G + "gmail.readonly", "Read your email", _MAIL),
    Scope(_G + "gmail.compose", "Write email drafts for you", _MAIL, writes=True),
    Scope(_G + "gmail.send", "Send email as you", _MAIL, writes=True),
    Scope(_G + "gmail.modify", "Read, label and organize your email", _MAIL, writes=True),
    Scope("https://mail.google.com/", "Fully manage your email", _MAIL, writes=True,
          sensitive=True),
    Scope(_G + "calendar.readonly", "See your calendar", _CAL),
    Scope(_G + "calendar.events", "See your calendar and add or change events", _CAL,
          writes=True),
    Scope(_G + "calendar", "Fully manage your calendars", _CAL, writes=True),
    Scope(_G + "contacts.readonly", "See your contacts", _CON),
    Scope(_G + "contacts", "See and update your contacts", _CON, writes=True),
    Scope(_G + "contacts.other.readonly", "See people you have emailed who are not in your contacts", _CON),
    Scope(_G + "drive.readonly", "Read your Google Drive files", _FILES),
    Scope(_G + "drive.file", "Open and edit only the Drive files you use with Neo", _FILES,
          writes=True),
    Scope(_G + "drive", "Read and edit your Google Drive files", _FILES, writes=True),
    Scope(_G + "youtube.upload", "Upload videos to your YouTube channel", _OTHER, writes=True),
    Scope(_G + "youtube.readonly", "See your YouTube channel", _OTHER),
    Scope(_G + "admin.directory.user.readonly", "See the people in your Google organization",
          _ADMIN, sensitive=True),
    Scope(_G + "admin.directory.device.chromeos",
          "See and manage Chrome devices in your Google organization", _ADMIN,
          writes=True, sensitive=True),
    Scope(_G + "apps.licensing", "See and assign product licenses in your Google organization",
          _ADMIN, writes=True, sensitive=True),
    Scope(_G + "admin.reports.audit.readonly",
          "Read sign-in and activity reports for your Google organization", _ADMIN,
          sensitive=True),
)

DEFAULT_SCOPES: tuple[str, ...] = (
    "openid", "email", "profile",
    _G + "gmail.readonly", _G + "gmail.compose",
    _G + "calendar.events", _G + "drive", _G + "contacts.readonly",
)


def _file_client() -> dict:
    blob = creds_file("oauth_client.json")
    inner = blob.get("installed") or blob.get("web")
    return inner if isinstance(inner, dict) else blob


def resolve(files: bool = True) -> tuple[OrgApp, str]:
    fc = _file_client() if files else {}
    cid, src = setting("oauth_google_client_id"), "settings"
    if not cid:
        cid, src = env("GOOGLE_CLIENT_ID"), "env"
    if not cid:
        cid, src = str(fc.get("client_id") or "").strip(), "file"
    secret = (system_secret("google_app") or env("GOOGLE_CLIENT_SECRET")
              or str(fc.get("client_secret") or "").strip())
    return (OrgApp(provider="google", client_id=cid, has_secret=bool(secret),
                   source=src if cid else "none"), secret)


def refresh(app: OrgApp, token: dict, blob: dict, secret: str
            ) -> tuple[str, dict[str, str]]:
    """Same precedence as integrations_registry._google_refresh_form: the
    token's own issuing client first, then the org app, then the raw client
    file the row points at."""
    client_id = token.get("client_id") or app.client_id or blob.get("client_id", "")
    client_secret = token.get("client_secret") or secret or blob.get("client_secret", "")
    endpoint = token.get("token_uri") or PROVIDER.token_url
    return endpoint, {
        "grant_type": "refresh_token",
        "refresh_token": str(token.get("refresh_token") or ""),
        "client_id": client_id,
        "client_secret": client_secret,
    }


PROVIDER = Provider(
    id="google",
    display="Google",
    auth_kind="oauth2",
    authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
    token_url="https://oauth2.googleapis.com/token",
    discovery_url="https://accounts.google.com/.well-known/openid-configuration",
    scopes=SCOPES,
    default_scopes=DEFAULT_SCOPES,
    slug_prefixes=("google_",),
    config_fields=(
        ConfigField("oauth_google_client_id", "OAuth client ID",
                    help="Ends with .apps.googleusercontent.com"),
        ConfigField("secret", "Client secret", secret=True),
    ),
    setup_steps=(
        "Google Cloud Console, APIs & Services, Credentials, Create credentials, "
        "OAuth client ID, type Web application.",
        "Authorized redirect URI: {redirect_uri}",
        "Enable the Gmail, Calendar, Drive and People APIs for the project.",
        "Paste the client ID and client secret here.",
    ),
    console_url="https://console.cloud.google.com/apis/credentials",
    refresh=refresh,
    resolve=resolve,
    secret_name="google_app",
)
