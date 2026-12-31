"""Slack as a connection provider.

The per-person connect already runs on the data record
``neo/domain/app_records/slack.json`` through the generic engine
(``neo/domain/app_auth.py``), whose client comes from
``slack_oauth_client.json`` (written by the setup wizard). This module adds
what the record does not have: plain-language sentences for each scope, and
settings/vault-first resolution of the org's Slack app with that file as the
fallback. Bot/app tokens stay where they are (vault ``app:slack:*``, then env).
"""
from __future__ import annotations

from . import ConfigField, OrgApp, Provider, Scope, creds_file, env, setting, system_secret

_ID, _CHAT, _PEOPLE = "identity", "chat", "people"

SCOPES: tuple[Scope, ...] = (
    Scope("search:read", "Search messages and files you can see", _CHAT),
    Scope("chat:write", "Send messages as you", _CHAT, writes=True),
    Scope("im:history", "Read your direct messages", _CHAT),
    Scope("im:read", "See your direct message conversations", _CHAT),
    Scope("im:write", "Start direct messages for you", _CHAT, writes=True),
    Scope("mpim:history", "Read your group direct messages", _CHAT),
    Scope("mpim:read", "See your group direct message conversations", _CHAT),
    Scope("groups:history", "Read private channels you are in", _CHAT),
    Scope("groups:read", "See private channels you are in", _CHAT),
    Scope("channels:history", "Read public channels", _CHAT),
    Scope("channels:read", "See public channel names", _CHAT),
    Scope("users:read", "See people in your Slack workspace", _PEOPLE),
    Scope("users:read.email", "See email addresses of people in your Slack workspace", _PEOPLE),
    Scope("identity.basic", "Know who you are in Slack", _ID),
)


def resolve(files: bool = True) -> tuple[OrgApp, str]:
    fc = creds_file("slack_oauth_client.json") if files else {}
    cid, src = setting("oauth_slack_client_id"), "settings"
    if not cid:
        cid, src = str(fc.get("client_id") or "").strip(), "file"
    if not cid:
        cid, src = env("SLACK_CLIENT_ID"), "env"
    secret = (system_secret("slack_app") or str(fc.get("client_secret") or "").strip()
              or env("SLACK_CLIENT_SECRET"))
    return (OrgApp(provider="slack", client_id=cid, has_secret=bool(secret),
                   source=src if cid else "none"), secret)


PROVIDER = Provider(
    id="slack",
    display="Slack",
    auth_kind="oauth2",
    authorize_url="https://slack.com/oauth/v2/authorize",
    token_url="https://slack.com/api/oauth.v2.access",
    scopes=SCOPES,
    default_scopes=tuple(s.id for s in SCOPES if s.id != "identity.basic"),
    slugs=("slack",),
    config_fields=(
        ConfigField("oauth_slack_client_id", "Client ID",
                    help="Basic Information, App Credentials"),
        ConfigField("secret", "Client secret", secret=True),
    ),
    setup_steps=(
        "api.slack.com/apps, Create New App, From a manifest.",
        "OAuth & Permissions, Redirect URL: {redirect_uri}",
        "Basic Information, App Credentials: paste the Client ID and Client Secret here.",
    ),
    console_url="https://api.slack.com/apps",
    refresh=None,  # generic engine (app_auth.fresh_blob) owns Slack refresh
    resolve=resolve,
    secret_name="slack_app",
    signin_reads_files=True,
)
