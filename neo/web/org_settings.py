"""One import for every per-org value the web app needs.

Thin layer over ``neo.core.org_config`` so neo/web and tools/ never carry an
organization's email, domain, people or paths. Everything returns a NEUTRAL
value when unconfigured ("" / empty set / the generic word), never another
org's data.

The H3 keys (neo/core/org_keys/H3.py) are registered here with setdefault so
this module works whether or not the org_keys auto-loader is present.
"""
from __future__ import annotations

import json
import os
from neo.core.config import setting
from typing import Any

from neo.core import org_config

try:  # register H3's keys (idempotent; the auto-loader may already have)
    from neo.core.org_keys.H3 import KEYS as _H3_KEYS
    for _k, _v in _H3_KEYS.items():
        org_config.REGISTRY.setdefault(_k, _v)
except Exception:  # noqa: BLE001
    _H3_KEYS = {}

DEFAULT_ASSISTANT_NAME = "Neo"
PRODUCT_NAME = "Neo"


def get(key: str, default: Any = None, *, db: Any = None) -> Any:
    try:
        v = org_config.get(key, db=db)
    except Exception:  # noqa: BLE001 -- a settings read never breaks a caller
        return default
    return default if v in (None, "") and default is not None else v


def csv(key: str, *, db: Any = None) -> list[str]:
    raw = get(key, "", db=db) or ""
    return [p.strip() for p in str(raw).split(",") if p.strip()]


def primary_user_email(*, db: Any = None) -> str:
    try:
        return org_config.primary_user_email(db=db) or ""
    except Exception:  # noqa: BLE001
        return (setting("PRIMARY_USER") or "").strip().lower()


def assistant_mailbox(*, db: Any = None) -> str:
    try:
        return org_config.assistant_mailbox(db=db) or ""
    except Exception:  # noqa: BLE001
        return ""


def public_base_url(*, db: Any = None) -> str:
    try:
        return org_config.public_base_url(db=db) or ""
    except Exception:  # noqa: BLE001
        return ""


def internal_domains(*, db: Any = None) -> set[str]:
    try:
        return set(org_config.internal_email_domains(db=db))
    except Exception:  # noqa: BLE001
        return set()


def assistant_name(*, db: Any = None) -> str:
    env = (os.environ.get("NEO_ASSISTANT_NAME") or setting("ASSISTANT_NAME") or "").strip()
    if env:
        return env
    return (get("assistant_name", DEFAULT_ASSISTANT_NAME, db=db) or DEFAULT_ASSISTANT_NAME).strip() \
        or DEFAULT_ASSISTANT_NAME


def display_name_for(email: str, store: Any = None) -> str:
    """A person's first name from the users table, else their mailbox
    local-part, else the generic "the requester". Never a hardcoded name."""
    email = (email or "").strip().lower()
    if not email:
        return "the requester"
    # Cross-task agent post (author "task:<n>"): name the task, not a person.
    if email.startswith("task:") and email[5:].isdigit():
        return f"Task {int(email[5:])}"
    try:
        if store is not None:
            row = store.get_user(email)
            name = ((row or {}).get("name") or "").strip()
            if name:
                return name.split()[0]
    except Exception:  # noqa: BLE001
        pass
    return email.split("@", 1)[0].split(".")[0].capitalize() or "the requester"


def primary_user_name(store: Any = None) -> str:
    return display_name_for(primary_user_email(), store)


def google_secondary_identities(*, db: Any = None) -> dict[str, dict]:
    """{slug: {expected_account, scopes, display_name}} from
    ``google_secondary_identities`` (JSON). Bad JSON = none."""
    raw = get("google_secondary_identities", "", db=db) or ""
    if not raw:
        return {}
    try:
        rows = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    out: dict[str, dict] = {}
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict) and r.get("slug"):
            slug = str(r["slug"]).strip()
            out[slug] = {k: v for k, v in r.items() if k != "slug"}
    return out


def is_secondary_google_slug(slug: str, *, db: Any = None) -> bool:
    """True when ``slug`` is one of the org's account-pinned secondary
    Google identities (configured, never named in code)."""
    try:
        return bool(slug) and slug in google_secondary_identities(db=db)
    except Exception:  # noqa: BLE001
        return False


class SlugMap(dict):
    """A static slug→value table that also answers ``secondary_value`` for
    the org's configured secondary Google identity slugs."""

    def __init__(self, static: dict, secondary_value: Any,
                 browser_apps: tuple[str, ...] = ()):
        super().__init__(static)
        self._secondary_value = secondary_value
        # Per-person browser-session rows (``<app>_<who>_browser``) are org
        # data seeded at runtime; fold them under their app by SHAPE rather
        # than by naming any person's slug here.
        self._browser_apps = tuple(browser_apps)

    def _browser_app(self, key: str):
        if not key.endswith("_browser"):
            return None
        for app in self._browser_apps:
            if key.startswith(app + "_") and len(key) > len(app) + len("_browser"):
                return app
        return None

    def __missing__(self, key):
        if isinstance(key, str) and is_secondary_google_slug(key):
            return self._secondary_value
        if isinstance(key, str):
            app = self._browser_app(key)
            if app:
                return app
        raise KeyError(key)

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def __contains__(self, key) -> bool:
        return dict.__contains__(self, key) or (
            isinstance(key, str) and (is_secondary_google_slug(key)
                                      or self._browser_app(key) is not None))


def org_summary(*, db: Any = None) -> dict:
    """What the SPA may know about the org (served with /api/me)."""
    return {
        "assistant_name": assistant_name(db=db),
        "product_name": PRODUCT_NAME,
        "assistant_mailbox": assistant_mailbox(db=db),
        "internal_domains": sorted(internal_domains(db=db)),
    }
