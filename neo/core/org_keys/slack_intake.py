"""Org setting for the unified Slack intake (Neo G1 single door).

Whether Slack turns route through the session daemon — the same brain and
context the web app uses (D2/S3) — is org POLICY, so it
lives in the data layer and a super admin flips it from Settings /
``PATCH /api/org/config``, not by editing a unit file and restarting the
Slack service. The flag sat unset in env for two weeks because flipping it
required a credentials-file edit; that is the trap this key removes.

Tri-state: ``None`` (unset) follows the historical ``ECHO_SLACK_UNIFIED``
env var; ``True``/``False`` is the org's explicit choice and wins over env,
so an org can switch the unified path OFF even where a unit file still sets
the env var. The legacy Slack path stays intact underneath either way:
every daemon failure falls back to it per turn.
"""

KEYS = {
    "slack_unified_enabled": (
        bool, None,
        "Route Slack messages through the same session brain as the web app "
        "(one intake, shared context and cards). Off = the legacy standalone "
        "Slack path. Unset = follow the NEO_SLACK_UNIFIED env var. Either "
        "way, a daemon failure falls back to the legacy path for that turn.",
        True,
    ),
}
