"""Org setting for the coding-engine layer (G2 step 5).

Whether Neo may delegate repo work to a coding engine (Claude Code, Codex) is
org POLICY, so it lives in the data layer and a super admin flips it from
Settings / ``PATCH /api/org/config`` -- not by editing a credentials file and
restarting services (Avery: "turn it on").

Tri-state: ``None`` (unset) follows the historical ``ECHO_CODE_ENGINES`` env
var; ``True``/``False`` is the org's explicit choice and wins over env, so an
org can switch engines OFF even where a unit file still sets the env var.
"""

KEYS = {
    "code_engines_enabled": (
        bool, None,
        "Let super-admin turns delegate coding jobs to a sandboxed coding "
        "engine (Claude Code, Codex). The engine works on a private clone and "
        "returns only a patch; every write still goes through the test gate "
        "and an Approve tap. Unset = follow the NEO_CODE_ENGINES env var.",
        True,
    ),
}
