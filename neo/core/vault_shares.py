"""Vault entry sharing — people and org groups.

Share a vault entry with one person or with a whole group.

Shares are ROWS in state.db (same connection discipline as org_groups /
org_apps), never fields in the encrypted vault file: the creds dir is
read-only to most processes, and a share is an ACL, not a secret.

    vault_entry_shares(entry_id, email)          one person
    vault_entry_group_shares(entry_id, group_id) an org group

Group membership is resolved LIVE at every check (the org_app_group_shares
precedent): joining a group grants everything shared with it, leaving
revokes the lot, deleting the group drops its share rows.

The rules, kept here so routes can't drift:

* Only the OWNER shares, unshares, edits or deletes. A viewer reads.
* A viewer must be a current, non-guest org member AT CHECK TIME. Sharing to
  a guest or to an email with no ``users`` row is refused; a share whose
  target later becomes a guest (or is removed) simply stops granting.
* Every share/unshare is audited via log.info (ids + emails, never values).
"""
from __future__ import annotations

import logging
import sqlite3
import time
from typing import Any

log = logging.getLogger("vault_shares")

_MEMBER_ROLES = ("member", "admin", "super_admin", "owner")


def _org_apps():
    from neo.domain import org_apps  # noqa: WPS433
    return org_apps


def _org_groups():
    from neo.core import org_groups  # noqa: WPS433
    return org_groups


def _conn() -> sqlite3.Connection:
    conn = _org_groups()._conn()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS vault_entry_shares ("
        " entry_id TEXT NOT NULL,"
        " email TEXT NOT NULL,"
        " shared_by TEXT,"
        " created_at INTEGER,"
        " PRIMARY KEY (entry_id, email))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS vault_entry_group_shares ("
        " entry_id TEXT NOT NULL,"
        " group_id INTEGER NOT NULL,"
        " shared_by TEXT,"
        " created_at INTEGER,"
        " PRIMARY KEY (entry_id, group_id))"
    )
    return conn


def _norm(email: str | None) -> str:
    return (email or "").strip().lower()


def is_member(email: str | None) -> bool:
    """A current, non-guest org member (has a users row with a member role)."""
    return (_org_apps()._role_of(_norm(email)) or "") in _MEMBER_ROLES


def _owner_of(entry: dict[str, Any]) -> str:
    return _norm(entry.get("owner"))


def _require_owner(entry: dict[str, Any] | None, actor: str,
                   actor_is_primary: bool) -> str:
    from neo.core import vault  # noqa: WPS433
    a = _norm(actor)
    if not entry or not a or not vault.owned_by(
            entry, a, owner_is_primary=actor_is_primary):
        raise PermissionError("owner_only")
    return a


# ---------------------------------------------------------------------------
# Writes — owner only
# ---------------------------------------------------------------------------


def share_entry(entry: dict[str, Any], *, email: str | None = None,
                group_id: int | None = None, actor: str,
                actor_is_primary: bool = False) -> dict:
    """Share ``entry`` with one person OR one group. Idempotent."""
    a = _require_owner(entry, actor, actor_is_primary)
    eid = str(entry.get("id"))
    now = int(time.time())
    if (email is None) == (group_id is None):
        raise ValueError("share with exactly one of email or group_id")
    if email is not None:
        e = _norm(email)
        if "@" not in e:
            raise ValueError("share target must be an email")
        if e == a or e == _owner_of(entry):
            raise ValueError("that is the entry's owner")
        role = _org_apps()._role_of(e)
        if role == "guest":
            raise ValueError("guests can't be given vault entries")
        if role not in _MEMBER_ROLES:
            raise ValueError(f"{e} isn't a member of this org")
        conn = _conn()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO vault_entry_shares (entry_id, email,"
                " shared_by, created_at) VALUES (?, ?, ?, ?)", (eid, e, a, now))
            conn.commit()
        finally:
            conn.close()
        log.info("vault share: entry %s shared with %s by %s", eid, e, a)
        return {"email": e}
    try:
        gid = int(group_id)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError("group_id must be a number") from None
    if _org_groups().get_group(gid) is None:
        raise ValueError(f"no group {gid}")
    conn = _conn()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO vault_entry_group_shares (entry_id,"
            " group_id, shared_by, created_at) VALUES (?, ?, ?, ?)",
            (eid, gid, a, now))
        conn.commit()
    finally:
        conn.close()
    log.info("vault share: entry %s shared with group %s by %s", eid, gid, a)
    return {"group_id": gid}


def unshare_entry(entry: dict[str, Any], *, email: str | None = None,
                  group_id: int | None = None, actor: str,
                  actor_is_primary: bool = False) -> bool:
    a = _require_owner(entry, actor, actor_is_primary)
    eid = str(entry.get("id"))
    if (email is None) == (group_id is None):
        raise ValueError("unshare exactly one of email or group_id")
    conn = _conn()
    try:
        if email is not None:
            n = conn.execute(
                "DELETE FROM vault_entry_shares WHERE entry_id = ? AND email = ?",
                (eid, _norm(email))).rowcount
            target = _norm(email)
        else:
            try:
                gid = int(group_id)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                raise ValueError("group_id must be a number") from None
            n = conn.execute(
                "DELETE FROM vault_entry_group_shares WHERE entry_id = ?"
                " AND group_id = ?", (eid, gid)).rowcount
            target = f"group {gid}"
        conn.commit()
    finally:
        conn.close()
    log.info("vault unshare: entry %s from %s by %s (removed=%s)",
             eid, target, a, bool(n))
    return bool(n)


def forget_entry(entry_id: str) -> None:
    """Drop every share row of a deleted entry — a later entry that reuses the
    id must not inherit a grant nobody made for it."""
    conn = _conn()
    try:
        conn.execute("DELETE FROM vault_entry_shares WHERE entry_id = ?",
                     (str(entry_id),))
        conn.execute("DELETE FROM vault_entry_group_shares WHERE entry_id = ?",
                     (str(entry_id),))
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def shares_of(entry_id: str) -> dict:
    """``{"people": [{email, shared_by, created_at}], "groups": [{id, name,
    member_count, shared_by, created_at}]}`` for one entry."""
    conn = _conn()
    try:
        people = [dict(r) for r in conn.execute(
            "SELECT email, shared_by, created_at FROM vault_entry_shares"
            " WHERE entry_id = ? ORDER BY email", (str(entry_id),))]
        groups = [dict(r) for r in conn.execute(
            "SELECT s.group_id AS id, g.name AS name, s.shared_by,"
            " s.created_at, (SELECT COUNT(*) FROM org_group_members m"
            " WHERE m.group_id = s.group_id) AS member_count"
            " FROM vault_entry_group_shares s JOIN org_groups g"
            " ON g.id = s.group_id WHERE s.entry_id = ?"
            " ORDER BY lower(g.name)", (str(entry_id),))]
    finally:
        conn.close()
    return {"people": people, "groups": groups}


def shared_entry_ids_for(email: str | None) -> set[str]:
    """Every entry id shared with ``email`` directly or via a group they are
    in RIGHT NOW. Empty for guests and non-members."""
    e = _norm(email)
    if not e or not is_member(e):
        return set()
    gids = sorted(_org_groups().group_ids_of(e))
    conn = _conn()
    try:
        ids = {str(r["entry_id"]) for r in conn.execute(
            "SELECT entry_id FROM vault_entry_shares WHERE email = ?", (e,))}
        if gids:
            marks = ",".join("?" * len(gids))
            ids |= {str(r["entry_id"]) for r in conn.execute(
                "SELECT entry_id FROM vault_entry_group_shares"
                f" WHERE group_id IN ({marks})", gids)}
    finally:
        conn.close()
    return ids


def can_view(entry: dict[str, Any] | None, email: str | None, *,
             is_primary: bool = False) -> bool:
    """Owner, OR a current non-guest member with a direct share, OR a member
    of a group the entry is shared with. The ONE read gate."""
    if not entry or not _norm(email):
        return False
    from neo.core import vault  # noqa: WPS433
    if vault.owned_by(entry, email, owner_is_primary=is_primary):
        return True
    return str(entry.get("id")) in shared_entry_ids_for(email)
