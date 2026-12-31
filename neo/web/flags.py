"""Process-level feature flags for the web app.

The binding contract (multi-tenant-DESIGN): ``VULCAN_MULTI_USER`` defaults
**OFF**. When OFF, Neo behaves EXACTLY as the single-tenant the owner deployment
— same DB queries (no owner filtering), same global/legacy token files, same
allowlist semantics, same session shape on the hot path. Every multi-user
code path is additive and gated behind ``multi_user_enabled()``; nothing on
the existing path changes behavior when the flag is unset.
"""
from __future__ import annotations

import os

_TRUTHY = {"1", "true", "yes", "on"}


def multi_user_enabled() -> bool:
    """True iff ``VULCAN_MULTI_USER`` is set to a truthy value.

    OFF (unset / empty / any non-truthy value) is the explicit back-compat
    default — read this everywhere a multi-user seam is gated."""
    return os.environ.get("VULCAN_MULTI_USER", "").strip().lower() in _TRUTHY


def allowed_email_domains() -> set[str]:
    """Domains auto-allowed when the multi-user flag is ON (configurable via
    ``VULCAN_ALLOWED_DOMAINS``, comma-separated; else the org setting
    ``allowed_email_domains``; empty when neither is set).

    Only consulted on the flag-ON path — with the flag OFF the sole gate is
    ``VULCAN_ALLOWED_EMAILS`` (today's behavior), so this is never read."""
    raw = os.environ.get("VULCAN_ALLOWED_DOMAINS")
    if raw is None:
        # Not pinned in env: the org setting (allowed_email_domains), which on
        # an install that predates org settings is today's value and on a
        # fresh install is EMPTY — no other org's domain is ever a default.
        try:
            from neo.core import org_config
            return set(org_config.allowed_email_domains())
        except Exception:  # noqa: BLE001
            raw = ""  # settings unreadable: no domain is auto-allowed
    return {
        d.strip().lower().lstrip("@")
        for d in raw.strip().split(",")
        if d.strip()
    }
