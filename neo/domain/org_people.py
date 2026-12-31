"""Who is who in THIS org, read from the database — never from code.

The domain layer used to name one org's people and addresses inline (its
primary user, his admin account, the support list, the assistant's mailbox).
Those are deployment data. This module is the one read path for them:

  * ``primary_email()`` / ``primary_name()`` — the instance's primary user
    (org_config ``primary_user_email``; the display name from ``users.name``).
  * ``assistant_name()`` — the assistant persona (org setting
    ``assistant_name``, default "Neo").
  * ``setting(key)`` — an H2 org setting (``neo/core/org_keys/H2.py``), "" when
    unset. Never raises.

Everything degrades NEUTRALLY: no configured primary user means generic
wording ("the primary user"), never somebody else's name.
"""
from __future__ import annotations

import os
import sqlite3
from typing import Any
from neo.core.config import env_get
from neo.core.legacy_names import LEGACY_ENV_PRIMARY_DM, LEGACY_ENV_PRIMARY_USER_ID

DEFAULT_ASSISTANT_NAME = "Neo"
GENERIC_PRIMARY = "the primary user"


def _org_config():
    from neo.core import org_config  # local: keep import cheap + cycle-free
    try:
        from neo.core.org_keys import H2 as _h2
        for k, spec in _h2.KEYS.items():
            org_config.REGISTRY.setdefault(k, spec)
    except Exception:  # noqa: BLE001
        pass
    org_config.REGISTRY.setdefault(
        "assistant_name",
        (str, DEFAULT_ASSISTANT_NAME,
         "The assistant's persona name shown to members (default Neo).", False))
    return org_config


def setting(key: str, default: str = "", *, db: Any = None) -> str:
    """An org setting as a stripped string; ``default`` when unset/unreadable."""
    try:
        v = _org_config().get(key, db=db)
    except Exception:  # noqa: BLE001
        return default
    if v is None:
        return default
    v = str(v).strip()
    return v or default


def setting_list(key: str, *, db: Any = None) -> list[str]:
    """A comma-separated setting as a lowercased list."""
    return [p.strip().lower() for p in setting(key, db=db).split(",") if p.strip()]


def assistant_name(*, db: Any = None) -> str:
    env = (env_get("NEO_ASSISTANT_NAME") or "").strip()
    if env:
        return env
    return setting("assistant_name", DEFAULT_ASSISTANT_NAME, db=db)


def primary_email(*, db: Any = None) -> str:
    """The primary user's email, '' when the org has not configured one."""
    try:
        return (_org_config().primary_user_email(db=db) or "").strip().lower()
    except Exception:  # noqa: BLE001
        from neo.core.config import setting as _env_setting
        return (_env_setting("PRIMARY_USER") or "").strip().lower()


def _db_path(db: Any = None) -> str | None:
    try:
        return str(_org_config()._db_path(db))
    except Exception:  # noqa: BLE001
        return None


def display_name(email: str | None, *, db: Any = None, first: bool = True) -> str:
    """``users.name`` for ``email`` (first word when ``first``), else a name
    derived from the local part ("alex.example" -> "Alex"), else ''."""
    e = (email or "").strip().lower()
    if not e:
        return ""
    path = _db_path(db)
    if path and os.path.exists(path):
        try:
            c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
            try:
                row = c.execute("SELECT name FROM users WHERE lower(email)=?", (e,)).fetchone()
            finally:
                c.close()
            name = (row[0] or "").strip() if row else ""
            if name:
                return name.split()[0] if first else name
        except sqlite3.Error:
            pass
    local = e.split("@")[0]
    parts = [p for p in local.replace("_", ".").replace("-", ".").split(".") if p]
    if not parts:
        return ""
    if first:
        return parts[0][:1].upper() + parts[0][1:]
    return " ".join(p[:1].upper() + p[1:] for p in parts)


def person_names(*, db: Any = None, extra_emails: tuple[str, ...] = ()) -> list[str]:
    """Every org person's display name: full names from ``users.name`` (plus
    the primary user and any ``extra_emails``, e.g. a turn's requester, via
    :func:`display_name`). Used by the outbound sign-off guard to recognise
    "Best, <a human>" on mail sent from the assistant's mailbox. Read-only;
    [] on any error. Never includes the assistant's own name."""
    names: list[str] = []
    path = _db_path(db)
    if path and os.path.exists(path):
        try:
            c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
            try:
                rows = c.execute(
                    "SELECT name FROM users WHERE name IS NOT NULL AND name != ''"
                ).fetchall()
            finally:
                c.close()
            names.extend((r[0] or "").strip() for r in rows)
        except sqlite3.Error:
            pass
    for e in (primary_email(db=db), *extra_emails):
        if e:
            n = display_name(e, db=db, first=False)
            if n:
                names.append(n)
    me = assistant_name(db=db).strip().lower()
    out: list[str] = []
    seen: set[str] = set()
    for n in names:
        k = n.strip().lower()
        if k and k != me and k not in seen:
            seen.add(k)
            out.append(n.strip())
    return out


def primary_name(default: str = GENERIC_PRIMARY, *, db: Any = None, first: bool = True) -> str:
    """The primary user's display name, or ``default`` when none is configured."""
    return display_name(primary_email(db=db), db=db, first=first) or default


# -- Slack identities (env wins; org setting next; '' = feature off) ---------
def _env_or_setting(env_names: tuple[str, ...], key: str) -> str:
    for n in env_names:
        v = (os.environ.get(n) or "").strip()
        if v:
            return v
    return setting(key)


def slack_primary_dm() -> str:
    """The bot<->primary-user DM channel id, '' when not configured.
    Env NEO_DM_CHANNEL (or its legacy name, see neo.core.legacy_names), then
    the org setting."""
    return _env_or_setting(("NEO_DM_CHANNEL", *LEGACY_ENV_PRIMARY_DM),
                           "slack_primary_dm_channel")


def slack_bot_user_id() -> str:
    """The bot's Slack user id from env/config; '' = caller resolves it
    via auth.test (see neo.channels.slack.bot._bot_user_id)."""
    return _env_or_setting(("NEO_SLACK_BOT_USER_ID", "SLACK_BOT_USER_ID"), "slack_bot_user_id")


def slack_owner_user_ids() -> set[str]:
    """Explicitly configured data-owner Slack ids (may be empty)."""
    raw = _env_or_setting(("NEO_OWNER_USER_IDS", "ECHO_OWNER_USER_IDS"), "slack_owner_user_ids")
    return {u.strip() for u in raw.split(",") if u.strip()}


def slack_primary_user_id() -> str:
    """The primary user's Slack user id, '' when none is configured.

    Env NEO_SLACK_PRIMARY_USER_ID, then the legacy name (neo.core.legacy_names),
    then the FIRST configured data owner (slack_owner_user_ids: env
    ECHO_/NEO_OWNER_USER_IDS, else the org setting). Never a literal id: the
    original deployment's id lives in its org settings, not in code."""
    for n in ("NEO_SLACK_PRIMARY_USER_ID", *LEGACY_ENV_PRIMARY_USER_ID):
        v = (os.environ.get(n) or "").strip()
        if v:
            return v
    raw = _env_or_setting(("NEO_OWNER_USER_IDS", "ECHO_OWNER_USER_IDS"), "slack_owner_user_ids")
    return next((u.strip() for u in raw.split(",") if u.strip()), "")


def roles_readable(*, db: Any = None) -> bool:
    """False when there is a user list that cannot be read right now (locked,
    damaged): a "no" from :func:`is_super_admin_email` then means nothing."""
    path = _db_path(db)
    if not path or not os.path.exists(path):
        return True
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
        try:
            c.execute("SELECT role FROM users LIMIT 1").fetchone()
        finally:
            c.close()
    except sqlite3.Error:
        return False
    return True


def is_super_admin_email(email: str | None, *, db: Any = None) -> bool:
    """True when ``email`` holds the super-admin role (legacy 'owner'
    counts). Read-only; False on any error."""
    e = (email or "").strip().lower()
    path = _db_path(db)
    if not e or not path or not os.path.exists(path):
        return False
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
        try:
            row = c.execute("SELECT role FROM users WHERE lower(email)=?", (e,)).fetchone()
        finally:
            c.close()
    except sqlite3.Error:
        return False
    return bool(row) and (row[0] or "").strip().lower() in ("super_admin", "owner")
