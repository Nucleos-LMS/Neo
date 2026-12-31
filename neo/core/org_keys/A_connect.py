"""Per-org OAuth apps for the connection providers.

The NON-secret half of "which OAuth app does this org use" for each provider
in ``neo/core/conn_providers``. The client secret never lives here: it is a
vault system secret (``microsoft_app`` / ``google_app`` / ``slack_app`` in
``neo/core/app_secrets.SYSTEM_SECRETS``). Every key defaults to "", and an
empty key means "use what this install used before" (env, then the creds-dir
client file), so adding these keys changes nothing for an existing install.
"""

KEYS = {
    "oauth_microsoft_client_id": (
        str, "", "Microsoft 365: the org's Entra app (client) ID. Empty = "
        "MICROSOFT_CLIENT_ID / m365_oauth_client.json.", True),
    "oauth_microsoft_tenant": (
        str, "", "Microsoft 365: the org's directory (tenant) ID. Empty = "
        "MICROSOFT_TENANT_ID, else 'common'.", True),
    "oauth_microsoft_scopes": (
        str, "", "Microsoft 365: space-separated permissions sign-in asks for. "
        "Empty = the built-in list (neo/web/auth.py MICROSOFT_GRAPH_SCOPES).", True),
    "oauth_google_client_id": (
        str, "", "Google: the org's OAuth client ID. Empty = GOOGLE_CLIENT_ID "
        "/ oauth_client.json.", True),
    "oauth_slack_client_id": (
        str, "", "Slack: the org's Slack app Client ID. Empty = "
        "slack_oauth_client.json.", True),
}
