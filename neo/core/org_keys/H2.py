"""Org settings owned by the domain/Slack channel/voice layer (swarm 2, H2).

Every value here used to be a literal in code (an address, a mailbox, a
domain, a person) that belonged to ONE org. It now lives in ``org_kv`` and is
edited in Settings / seeded at onboarding. ``org_config.REGISTRY`` merges this
file (``neo/core/org_keys/*.py``); ``neo.domain.org_people`` also registers it
on import so callers work before the loader lands.

Empty default = the feature degrades neutrally (off / generic wording / a
clear "configure X in Settings" refusal), never another org's value.

KEYS = {key: (type, default, description, admin_only)}
"""

KEYS = {
    # -- mail ---------------------------------------------------------------
    "mail_tenant_domain": (
        str, "",
        "The org's Microsoft 365 mail domain, used by per-member triage to "
        "decide whose mailbox is reachable through the org's Graph tenant. "
        "Empty = the first of allowed_email_domains.", True),
    "mail_triage_ops_cc": (
        str, "",
        "Address triage drafts CC when a follow-up touches scheduling, doc "
        "sharing or ops (an assistant / office manager). Empty = no "
        "automatic CC.", True),
    "mail_excluded_report_owners": (
        str, "",
        "Comma-separated task-owner addresses left out of the usage report "
        "(QA / service accounts).", True),
    # -- Microsoft 365 --------------------------------------------------------
    "m365_admin_user": (
        str, "",
        "UPN of the org's privileged Microsoft 365 admin identity (a "
        "separate admin account whose delegated token can manage licenses "
        "and directory roles). Empty = admin-only Graph calls are refused "
        "with a 'configure m365_admin_user' message.", True),
    # -- domains / hosts -----------------------------------------------------
    "domain_salesforce_instance_url": (
        str, "",
        "The org's Salesforce My Domain origin (https://<org>.my.salesforce.com) "
        "used by the browser-session contact lookup. Empty = that lookup "
        "reports 'not configured'.", True),
    # -- Slack ----------------------------------------------------------------
    "slack_primary_dm_channel": (
        str, "",
        "Slack DM channel id (D...) between the bot and the primary user: "
        "triage/heartbeat/hook alerts post there. Env NEO_DM_CHANNEL "
        "wins. Empty = those Slack posts are skipped (in-app only).", True),
    "slack_bot_user_id": (
        str, "",
        "The bot's own Slack user id (U...), used to detect @mentions. Env "
        "NEO_SLACK_BOT_USER_ID wins; empty = resolved once via Slack auth.test.", True),
    "slack_owner_user_ids": (
        str, "",
        "Comma-separated Slack user ids treated as DATA OWNERS (their own "
        "data, no sensitivity screen). Env NEO_OWNER_USER_IDS wins. Slack "
        "users whose email belongs to a super admin also count. Empty = only "
        "the role lookup applies.", True),
    # -- reports ---------------------------------------------------------------
    "mail_excluded_report_owners": (
        str, "",
        "Comma-separated owner emails of QA/synthetic accounts whose tasks "
        "are excluded from usage reports.", True),
}
