"""Channel privacy classification for the share-flow (ticket
`share-3-forward-thread-with-redaction`).

Given a Slack channel's member list, return the posture that drives how
aggressively `thread_forward.forward_thread` redacts the source thread
before posting it into the target channel:

  'self'     — just the super admin + Neo. No redaction needed (it's the super admin's
               own DM).
  'internal' — the super admin + only @example.com folks. Minimal redaction (drop
               obvious credentials; keep dollar figures, drafts, etc).
  'external' — the super admin + only non-staff folks. Aggressive redaction
               (strip $-figures over 5 digits, drop unrelated context).
  'mixed'    — the super admin + a blend of internal & external. Treated like
               'external' downstream (the loudest threat surface wins).

`classify_channel` reads each member's profile email via Slack's
`users.info` and matches the domain against `INTERNAL_EMAIL_DOMAINS`.
The super admin and Neo themselves are never queried — they're identified by
the `NEO_SLACK_PRIMARY_USER_ID` (legacy `NEO_SLACK_PRIMARY_USER_ID`) / `NEO_SLACK_BOT_USER_ID`
env vars (or constructor args for tests).

This module has zero side effects beyond the `client.users_info` reads
it makes. It does NOT cache; callers that classify the same channel
repeatedly should memoize at their own layer.
"""
from __future__ import annotations

import os
from typing import Iterable, Protocol

from neo.core.legacy_names import LEGACY_ENV_POSTURE_USER_ID


def _internal_domains() -> frozenset:
    """The org's own staff domains (org_config.internal_email_domains());
    empty when unconfigured - nobody is internal, never another org's domain."""
    try:
        from neo.core import org_config
        return frozenset(org_config.internal_email_domains())
    except Exception:  # noqa: BLE001
        return frozenset()


INTERNAL_EMAIL_DOMAINS = _internal_domains()


def _resolve_id(env_names: tuple[str, ...], override: str | None) -> str:
    """``override``, else the first env name that is set (neutral name first,
    legacy name second). No literal id: unset means '' (never 'self')."""
    if override:
        return override
    for n in env_names:
        v = os.environ.get(n, "")
        if v:
            return v
    return ""


# The primary user's Slack id for the posture check. The old env name
# (neo.core.legacy_names) is still read after the neutral one.
PRIMARY_ID_ENV = ("NEO_SLACK_PRIMARY_USER_ID", *LEGACY_ENV_POSTURE_USER_ID)


class _UsersInfoClient(Protocol):
    """Minimal slack_sdk surface used by `classify_channel`."""

    def users_info(self, *, user: str) -> dict: ...


def classify_channel(
    member_ids: Iterable[str],
    client: _UsersInfoClient,
    *,
    primary_user_id: str | None = None,
    bot_user_id: str | None = None,
) -> str:
    """Return the privacy posture for a channel given its member list.

    Args:
      member_ids: iterable of Slack user_ids in the channel.
      client: anything with a `.users_info(user=...)` call returning a
              Slack-shaped dict ({"user": {"profile": {"email": ...}}}).
              Tests inject a fake; production passes the WebClient.
      primary_user_id / bot_user_id: overrides for tests. Default to
              PRIMARY_ID_ENV and the `NEO_SLACK_BOT_USER_ID` env vars.

    Returns one of: 'self', 'internal', 'external', 'mixed'.

    Behavior notes:
      - The pair {the super admin, Neo} → 'self'. Order/duplicates don't matter.
      - the super admin and Neo are never classified themselves — they're
        identity, not third parties.
      - A member whose profile lookup fails or returns no email is
        treated as external (fail-loud — better to over-redact than
        leak).
      - Empty domain (no '@' in email) is treated as external for the
        same reason.
    """
    primary = _resolve_id(PRIMARY_ID_ENV, primary_user_id)
    bot = _resolve_id(("NEO_SLACK_BOT_USER_ID",), bot_user_id)

    members = set(member_ids)
    if not members:
        # No members at all is degenerate — treat as 'self' so we don't
        # crash callers. Realistically Slack never returns this.
        return "self"

    if members == {primary, bot} and primary and bot:
        return "self"

    has_internal = False
    has_external = False
    for uid in members:
        if uid == primary or uid == bot:
            continue
        domain = _lookup_domain(client, uid)
        if domain and domain in INTERNAL_EMAIL_DOMAINS:
            has_internal = True
        else:
            has_external = True

    if has_external and has_internal:
        return "mixed"
    if has_external:
        return "external"
    if has_internal:
        return "internal"
    # Only the super admin/bot remain — same as 'self'.
    return "self"


def _lookup_domain(client: _UsersInfoClient, uid: str) -> str:
    """Pull the email domain for `uid` from Slack. Returns '' on failure.

    Failures bucket to '' rather than raise — the caller treats '' as
    external so a flaky Slack response makes us over-redact, not leak.
    """
    try:
        info = client.users_info(user=uid)
    except Exception:
        return ""
    user = (info or {}).get("user") or {}
    profile = user.get("profile") or {}
    email = profile.get("email") or ""
    if "@" not in email:
        return ""
    return email.rsplit("@", 1)[-1].lower()
