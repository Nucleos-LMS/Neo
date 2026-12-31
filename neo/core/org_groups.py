"""Org groups — named sets of users, for sharing and ACLs (owner decision).

"Can we add groups to echo organization settings? So admins can create groups
and add users to groups? Then we can share with either individuals or
groups?" — this is the membership half. The things that can be shared with a
group hold their own (thing, group_id) rows (org_apps.org_app_group_shares is
the first); membership is resolved LIVE at every access check, so joining a
group grants access to everything shared with it and leaving revokes the lot.

Deliberately NOT wired into task/thread sharing yet — same request: "Don't
add groups to task share lists yet though, that can come later."

Gates: creating, renaming, deleting groups and editing membership is ADMIN
work (role admin / super_admin / legacy owner — the org-settings gate).
READING groups (names + membership) is any org member's right: a member
sharing their own app with a group has to be able to see what the groups are.
"""
from __future__ import annotations

import logging
import re
import sqlite3
import time

# Same state.db, same connection discipline, same role helpers — groups are
# org data exactly like app records.
from neo.domain import org_apps

log = logging.getLogger("org_groups")

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._&/-]{1,63}$")


# Same once-per-process-per-file memo as org_apps / app_ui: an
# app shared with a group reads membership on every can_view and every nginx
# authz subrequest, and re-running these CREATEs each time queued on state.db's
# write lock.
_schema_ready: set[tuple[str, int, int]] = set()


def _conn():
    # Stat BEFORE org_apps._conn(): it creates and fills a missing file, and a
    # replacement can land on the old inode, so a key read after it could
    # match a memo from the file that was deleted.
    path = str(org_apps._db_path())
    key = org_apps._schema_key(path)
    conn = org_apps._conn()
    if key is not None and key in _schema_ready:
        return conn
    try:
        _ensure_schema(conn)
    except BaseException:
        conn.close()
        raise
    key = org_apps._schema_key(path)
    if key is not None:
        with org_apps._schema_ready_lock:
            _schema_ready.add(key)
    return conn


def _ensure_schema(conn) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS org_groups ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " org TEXT NOT NULL DEFAULT 'default',"
        " name TEXT NOT NULL,"
        " created_by TEXT,"
        " created_at INTEGER)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS org_group_members ("
        " group_id INTEGER NOT NULL,"
        " email TEXT NOT NULL,"
        " added_by TEXT,"
        " added_at INTEGER,"
        " PRIMARY KEY (group_id, email))"
    )


def _is_admin(email: str | None) -> bool:
    return (org_apps._role_of(email) or "") in ("admin", "super_admin", "owner")


def _require_admin(actor: str | None) -> str:
    a = (actor or "").strip().lower()
    if not _is_admin(a):
        raise PermissionError("admin_only")
    return a


def _clean_name(name: str) -> str:
    n = str(name or "").strip()
    if not _NAME_RE.match(n):
        raise ValueError(
            "a group name is 2-64 chars of letters, digits, spaces and ._&/-")
    return n


def create_group(name: str, *, actor: str, org: str = "default") -> dict:
    a = _require_admin(actor)
    n = _clean_name(name)
    conn = _conn()
    try:
        dup = conn.execute(
            "SELECT id FROM org_groups WHERE org = ? AND lower(name) = ?",
            (org, n.lower())).fetchone()
        if dup:
            raise ValueError(f"a group named {n!r} already exists")
        cur = conn.execute(
            "INSERT INTO org_groups (org, name, created_by, created_at)"
            " VALUES (?, ?, ?, ?)", (org, n, a, int(time.time())))
        conn.commit()
        gid = int(cur.lastrowid)
    finally:
        conn.close()
    log.info("org_groups: %s created group %s (%s)", a, gid, n)
    return {"id": gid, "name": n, "members": []}


def rename_group(group_id: int, name: str, *, actor: str) -> None:
    a = _require_admin(actor)
    n = _clean_name(name)
    conn = _conn()
    try:
        row = conn.execute("SELECT org FROM org_groups WHERE id = ?",
                           (int(group_id),)).fetchone()
        if not row:
            raise ValueError(f"no group {group_id}")
        dup = conn.execute(
            "SELECT id FROM org_groups WHERE org = ? AND lower(name) = ?"
            " AND id != ?", (row["org"], n.lower(), int(group_id))).fetchone()
        if dup:
            raise ValueError(f"a group named {n!r} already exists")
        conn.execute("UPDATE org_groups SET name = ? WHERE id = ?",
                     (n, int(group_id)))
        conn.commit()
    finally:
        conn.close()
    log.info("org_groups: %s renamed group %s to %s", a, group_id, n)


def delete_group(group_id: int, *, actor: str) -> bool:
    """Membership and every share pointing at the group die with it — an
    orphaned group share that a future group id inherits would be a grant
    nobody made."""
    a = _require_admin(actor)
    conn = _conn()
    try:
        n = conn.execute("DELETE FROM org_groups WHERE id = ?",
                         (int(group_id),)).rowcount
        conn.execute("DELETE FROM org_group_members WHERE group_id = ?",
                     (int(group_id),))
        conn.execute("DELETE FROM org_app_group_shares WHERE group_id = ?",
                     (int(group_id),))
        try:  # vault shares (neo.core.vault_shares) — table may not exist yet
            conn.execute("DELETE FROM vault_entry_group_shares WHERE group_id = ?",
                         (int(group_id),))
        except sqlite3.OperationalError:
            pass
        conn.commit()
    finally:
        conn.close()
    if n:
        org_apps._bump_registry_cache()
        log.info("org_groups: %s deleted group %s", a, group_id)
    return bool(n)


def get_group(group_id: int) -> dict | None:
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT id, org, name, created_by, created_at FROM org_groups"
            " WHERE id = ?", (int(group_id),)).fetchone()
        if not row:
            return None
        members = [r["email"] for r in conn.execute(
            "SELECT email FROM org_group_members WHERE group_id = ?"
            " ORDER BY email", (int(group_id),))]
    finally:
        conn.close()
    out = dict(row)
    out["members"] = members
    return out


def list_groups(org: str = "default") -> list[dict]:
    conn = _conn()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT g.id, g.name, g.created_by, g.created_at,"
            " COUNT(m.email) AS member_count"
            " FROM org_groups g LEFT JOIN org_group_members m"
            " ON m.group_id = g.id WHERE g.org = ?"
            " GROUP BY g.id ORDER BY lower(g.name)", (org,))]
    finally:
        conn.close()


def add_member(group_id: int, email: str, *, actor: str) -> None:
    a = _require_admin(actor)
    e = (email or "").strip().lower()
    if "@" not in e:
        raise ValueError("a member is an email")
    if get_group(int(group_id)) is None:
        raise ValueError(f"no group {group_id}")
    conn = _conn()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO org_group_members (group_id, email,"
            " added_by, added_at) VALUES (?, ?, ?, ?)",
            (int(group_id), e, a, int(time.time())))
        conn.commit()
    finally:
        conn.close()
    org_apps._bump_registry_cache()


def remove_member(group_id: int, email: str, *, actor: str) -> None:
    _require_admin(actor)
    conn = _conn()
    try:
        conn.execute(
            "DELETE FROM org_group_members WHERE group_id = ? AND email = ?",
            (int(group_id), (email or "").strip().lower()))
        conn.commit()
    finally:
        conn.close()
    org_apps._bump_registry_cache()


def group_ids_of(email: str | None) -> set[int]:
    """Every group this person is in — the live half of group sharing."""
    e = (email or "").strip().lower()
    if not e:
        return set()
    conn = _conn()
    try:
        return {int(r["group_id"]) for r in conn.execute(
            "SELECT group_id FROM org_group_members WHERE email = ?", (e,))}
    finally:
        conn.close()
