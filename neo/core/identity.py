"""Identity resolver — WHO is this, canonically? (identity layer)

The ownership audit (workspaces/ownership_audit/report.md) found 83
misattributed tasks, all defaulting to the primary user because creation
paths never resolved the actual initiator, and because people appear under
multiple addresses (Slack workspace profile ≠ org login: member@example.com
is member@example.com, member@example.com is member@example.com, …).

This module EXTENDS the existing identity seam (``connections.canonical_user``
— the JSON registry that pools a person's multiple login accounts) rather
than duplicating it, and adds:

  * a DB-backed alias map (``user_aliases`` in state.db, Store.add_alias /
    Store.resolve_alias) for "same human, different address";
  * Slack resolution: owner ids → the PRIMARY user, everyone else via the
    cached ``users_info`` profile email (the bot token has users:read.email —
    verified by the audit), then alias-mapped;
  * a single fail-closed entry point, ``resolve_identity``: canonical
    lowercase email or None (never a guess).

POLICY (owner decision): humans own what they initiate; automation-spawned
tasks (meeting recaps, meeting prep) stay owned by the automation's account.
Callers that stamp task ownership pass the resolver's answer; a None answer
falls back to the pre-existing default (storage's PRIMARY default), so an
unresolvable sender never gets a made-up owner.
"""
from __future__ import annotations

import logging
import sqlite3
from neo.core.db_telemetry import connect as _db_connect  # writer-lock telemetry
from pathlib import Path

log = logging.getLogger("identity")

_MAX_ALIAS_HOPS = 3  # follow alias chains defensively, never loop forever


def _primary() -> str:
    return __import__("neo.core.branding", fromlist=["primary_email"]).primary_email()


def _owner_slack_ids() -> set[str]:
    """Slack ids that ARE the primary user — the same resolver bot.py reads
    (env ECHO_/NEO_OWNER_USER_IDS, else the ``slack_owner_user_ids`` org
    setting). Empty when unconfigured: no deployment inherits another's id."""
    from neo.domain import org_people
    return org_people.slack_owner_user_ids()


def _state_db_path() -> Path:
    """state.db location — one env override everywhere, so tests
    and dev boxes can point elsewhere without touching prod's file."""
    from neo.core import paths

    return Path(paths.state_db_path())


def _norm_alias_key(alias: str) -> str:
    """Lowercase + collapse whitespace — the storage-side normalization for
    alias keys (matches storage._norm_alias_key; kept local so read-only
    consumers don't need to import storage)."""
    return " ".join((alias or "").split()).lower()


def db_alias(alias: str, store=None) -> str | None:
    """user_aliases lookup: canonical email for ``alias``, or None.

    ``alias`` may be an email-form address or a
    NAME-form string ("Alex   Example" → "alex example") used by outbound
    Slack resolution. Prefers the caller's Store (tests / already-open
    handles); otherwise a best-effort READ-ONLY sqlite open of state.db —
    an absent table or DB is simply "no alias", never an error.
    """
    a = _norm_alias_key(alias)
    if not a:
        return None
    if store is not None:
        base = store._base if hasattr(store, "_base") else store
        try:
            return base.resolve_alias(a)
        except Exception:  # noqa: BLE001 — store without the helper / hiccup
            return None
    try:
        conn = sqlite3.connect(f"file:{_state_db_path()}?mode=ro", uri=True, timeout=5)
        row = conn.execute(
            "SELECT canonical FROM user_aliases WHERE alias = ?", (a,)
        ).fetchone()
        conn.close()
        return row[0] if row else None
    except Exception:  # noqa: BLE001 — table/db may not exist yet
        return None


def record_alias(alias: str, canonical: str, *, source: str | None = None,
                 store=None) -> bool:
    """AUTO-LEARN cache-write: idempotently record
    ``alias`` → ``canonical`` (INSERT OR IGNORE — an existing mapping is
    never overwritten). Used by slack_api when a users_info profile hands us
    a (real_name/display_name, email) pair, so future outbound resolution of
    the person's NAME survives a Slack profile that doesn't carry it.

    Best-effort and never raises; returns True only when a NEW row landed.
    The canonical side must be an email; self-maps/empties are refused.
    """
    a = _norm_alias_key(alias)
    c_email = (canonical or "").strip().lower()
    if not a or not c_email or a == c_email or "@" not in c_email:
        return False
    if store is not None:
        base = store._base if hasattr(store, "_base") else store
        try:
            return bool(base.add_alias(a, c_email, source=source))
        except Exception:  # noqa: BLE001
            return False
    try:
        import time as _t
        conn = _db_connect(str(_state_db_path()), timeout=5)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS user_aliases ("
            " alias TEXT PRIMARY KEY, canonical TEXT NOT NULL,"
            " source TEXT, added_at INTEGER)"
        )
        cur = conn.execute(
            "INSERT OR IGNORE INTO user_aliases "
            "(alias, canonical, source, added_at) VALUES (?, ?, ?, ?)",
            (a, c_email, source, int(_t.time())),
        )
        conn.commit()
        conn.close()
        return cur.rowcount > 0
    except Exception:  # noqa: BLE001 — cache-write must never break a send
        return False


def _connections():
    from neo.core import connections

    return connections


def resolve_email(email: str | None, store=None) -> str | None:
    """Normalize + alias-map + registry-pool an email to its canonical form.

    Chain: lowercase → user_aliases hops (DB) → connections.canonical_user
    (the JSON identity registry that pools a person's multiple accounts).
    An address we know nothing about is returned as itself (already
    canonical as far as we know); a non-email returns None.
    """
    e = (email or "").strip().lower()
    if not e or "@" not in e:
        return None
    for _ in range(_MAX_ALIAS_HOPS):
        nxt = db_alias(e, store=store)
        if not nxt or nxt == e:
            break
        e = nxt
    try:
        return _connections().canonical_user(email=e) or e
    except Exception:  # noqa: BLE001 — registry read failure: keep the email
        return e


def resolve_identity(
    *,
    email: str | None = None,
    slack_user_id: str | None = None,
    teams_sender: str | None = None,
    phone: str | None = None,
    store=None,
) -> str | None:
    """Resolve ANY external identity to a canonical lowercase email, or None.

    Fail-closed: when no email can be derived (bot sender, external Slack
    account with no profile email, bare AAD object id, unknown phone) the
    answer is None — callers keep their existing default behavior instead of
    inventing an owner.
    """
    if email:
        return resolve_email(email, store=store)

    if slack_user_id:
        sid = slack_user_id.strip()
        if sid in _owner_slack_ids():
            return _primary()
        prof_email = None
        try:
            from neo.channels.slack import slack_api  # cached users_info profile.email lookup

            prof_email = slack_api.user_email(sid)
        except Exception as e:  # noqa: BLE001 — Slack API down ≠ crash the turn
            log.warning("identity: slack users_info failed for %s: %s", sid, e)
        if prof_email:
            return resolve_email(prof_email, store=store)
        try:  # JSON identity registry may still know this Slack id
            return _connections().canonical_user(slack_uid=sid)
        except Exception:  # noqa: BLE001
            return None

    if teams_sender:
        s = teams_sender.strip()
        # Email/UPN senders resolve; a bare AAD object id has no address —
        # callers with Graph access resolve THAT first (teams.py does), and
        # anything unresolved stays None (fail closed).
        if "@" in s:
            return resolve_email(s, store=store)
        return None

    if phone:
        try:
            return _connections().canonical_user(phone=phone.strip())
        except Exception:  # noqa: BLE001
            return None

    return None
