"""Members an admin removed: they stay out until an admin invites them back.

Without this, an allowed email domain (or the env allow-list) would let the
address sign straight in again and quietly make a new row. One keyed hash per
sign-in address (neo/core/person_seal.py), never the address itself. While an
entry was made with a key this server does not have (a restore without the
credentials folder), everybody without a users row counts as removed: an
admin's invite still lets them in. Somebody who has a users row, or
whose address belongs to a person who has one, is not refused, so removing a
duplicate row locks nobody out.

Written by ``Store.remove_user`` in the same transaction as the removal, and
lifted by an admin's invite or by the installer on the server.

``removed_slack`` holds their Slack ids next to that, sealed the same way: a
server's Slack allowlist lets people in by id, and an id outlives a changed
address. Each entry names the removed address it belongs to, so that lifting
the one lifts the other.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from typing import Any, Iterable

from neo.core import person_seal
from neo.core.db_telemetry import connect
from neo.core.web_sessions import _path, person_key, write_cutoffs

log = logging.getLogger("neo.removed_members")

_DDL = ("CREATE TABLE IF NOT EXISTS removed_members ("
        "who TEXT PRIMARY KEY, at INTEGER NOT NULL)")
_DDL_SLACK = ("CREATE TABLE IF NOT EXISTS removed_slack ("
              "who TEXT NOT NULL, person TEXT NOT NULL, at INTEGER NOT NULL, "
              "PRIMARY KEY (who, person))")


class MemberRemoved(PermissionError):
    """An admin removed this person; only an admin's invite lets them back."""

    def __init__(self, msg: str = "This person was removed. An admin has to "
                                  "invite them back.") -> None:
        super().__init__(msg)


def _query(conn: sqlite3.Connection, sql: str, args: tuple) -> list:
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):
            return []
        raise


def _addresses(conn: sqlite3.Connection, email: str) -> list[str]:
    """This address and the same person's others that have no row of their own."""
    return [email] + [r[0] for r in _query(
        conn, "SELECT lower(alias) FROM user_aliases WHERE lower(canonical) = ? "
              "AND alias LIKE '%@%' AND lower(alias) NOT IN "
              "(SELECT lower(email) FROM users)", (email,))]


def _has_account(conn: sqlite3.Connection, email: str) -> bool:
    return bool(_query(
        conn, "SELECT 1 FROM users WHERE lower(email) = ? OR lower(email) IN "
              "(SELECT lower(canonical) FROM user_aliases WHERE lower(alias) = ?)",
        (email, email)))


def _slack_key(slack_id: str) -> str:
    return person_key("slack-id:" + slack_id)


def record(conn: sqlite3.Connection, email: str, slack_ids: Iterable[str] = ()) -> None:
    """Call it after the users row is gone, in the same transaction."""
    conn.execute(_DDL)
    k, now = person_seal.key_to_write(conn), int(time.time())
    people = [person_seal.seal(k, person_key(e)) for e in _addresses(conn, email)]
    conn.executemany("INSERT OR REPLACE INTO removed_members (who, at) VALUES (?, ?)",
                     [(p, now) for p in people])
    if _has_account(conn, email):       # a duplicate row went, the person is still here
        return
    conn.execute(_DDL_SLACK)
    conn.executemany("INSERT OR REPLACE INTO removed_slack (who, person, at) VALUES (?, ?, ?)",
                     [(person_seal.seal(k, _slack_key(u)), p, now)
                      for u in {(s or "").strip() for s in slack_ids} - {""} for p in people])


def lift(conn: sqlite3.Connection, email: str) -> None:
    conn.execute(_DDL)
    conn.execute(_DDL_SLACK)
    k = person_seal.key()
    who = [(person_key(e), person_seal.seal(k, person_key(e))) for e in _addresses(conn, email)]
    conn.executemany("DELETE FROM removed_members WHERE who IN (?, ?)", who)
    conn.executemany("DELETE FROM removed_slack WHERE who IN "
                     "(SELECT who FROM removed_slack WHERE person IN (?, ?))", who)


def listed(conn: sqlite3.Connection, email: str) -> bool:
    """Was this address removed, and not invited since? An invite takes the
    entry off the list, except one it cannot read; so its date counts too."""
    k, who = person_seal.key(), person_key(email)
    ours = person_seal.prefix(k) if k else ""
    at = [r[0] for r in _query(conn, "SELECT at FROM removed_members WHERE who IN (?, ?)",
                               (who, person_seal.seal(k, who)))]
    lost = [r[0] for r in _query(
        conn, "SELECT MAX(at) FROM removed_members WHERE instr(who, ':') > 0 "
              "AND substr(who, 1, ?) != ?", (len(ours) or 1, ours)) if r[0] is not None]
    if not at + lost or _invited_since(conn, email, max(at + lost)):
        return False
    if not at:
        log.error("the list of removed people was made with another key: nobody new "
                  "gets in without an admin's invite until %s is put back",
                  person_seal.KEY_FILENAME)
    return True


def slack_refused(store: Any, slack_id: str, email: str) -> bool:
    """Was the person with this Slack id removed? ``email`` is what Slack says
    now, "" when it says nothing: an address with an account here gets in, no
    address cannot. Entries made with a lost key could be anybody. Raises like
    ``refused``."""
    path = str(store) if isinstance(store, (str, os.PathLike)) else _path(store)
    if not slack_id or not os.path.exists(path):
        return False
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        k, who = person_seal.key(), _slack_key(slack_id)
        ours = person_seal.prefix(k) if k else ""
        rows = _query(c, "SELECT 1 FROM removed_slack WHERE who IN (?, ?) OR "
                         "(instr(who, ':') > 0 AND substr(who, 1, ?) != ?) LIMIT 1",
                      (who, person_seal.seal(k, who), len(ours) or 1, ours))
        e = (email or "").strip().lower()
        return bool(rows) and not (e and _has_account(c, e))
    finally:
        c.close()


def learn_slack_id(store: Any, slack_id: str, email: str) -> None:
    """Somebody on the list wrote in Slack: keep their id too, for the day
    their address there is another one. Only for an entry that surely is this
    address, checked again in the transaction that writes."""
    c = connect(str(store) if isinstance(store, (str, os.PathLike)) else _path(store), timeout=5)
    try:
        c.execute("BEGIN IMMEDIATE")
        e, k = (email or "").strip().lower(), person_seal.key()
        who = person_key(e)
        p = person_seal.seal(k, who)
        if (k and _query(c, "SELECT 1 FROM removed_members WHERE who IN (?, ?)", (who, p))
                and listed(c, e) and not _has_account(c, e)):
            c.execute(_DDL_SLACK)
            c.execute("INSERT OR IGNORE INTO removed_slack (who, person, at) VALUES (?, ?, ?)",
                      (person_seal.seal(k, _slack_key(slack_id)), p, int(time.time())))
        c.commit()
    finally:
        c.close()


def _invited_since(conn: sqlite3.Connection, email: str, at: int) -> bool:
    from neo.core.personal_accounts import phone_email
    e = (email or "").strip().lower()
    return any(e in ((to or "").strip().lower(), phone and phone_email(phone))
               for to, phone in _query(
                   conn, "SELECT email, phone FROM org_invites WHERE accepted_at IS NULL "
                         "AND created_at > ?", (at,)))


# Only somebody who was signed in leaves these.
_TRACES = (("user_passwords", "email"), ("push_subscriptions", "user_email"),
           ("user_settings", "user_email"))


def prepare(store: Any, *, find_earlier: bool, keep: Iterable[str] = ()) -> None:
    """At start-up: seal the entries an older version wrote plainly, and, once
    per database, put people on the list who were removed before there was one:
    signed in once, no users row now. ``keep`` are addresses the server's own
    settings let in. Those found are signed out as well. Never touches anybody
    who has a users row, under any of their addresses."""
    kept = {(e or "").strip().lower() for e in keep}
    c = connect(_path(store), timeout=15)
    found: list[str] = []
    try:
        c.execute("PRAGMA secure_delete = ON")
        c.execute("BEGIN IMMEDIATE")
        c.execute(_DDL)
        c.execute("CREATE TABLE IF NOT EXISTS removed_members_checked (at INTEGER NOT NULL)")
        if _query(c, "SELECT 1 FROM removed_members WHERE instr(who, ':') = 0 LIMIT 1", ()):
            person_seal.reseal(c, "removed_members", "at", person_seal.key_to_write(c))
        plain = _query(c, "SELECT who, person, at FROM removed_slack "
                          "WHERE instr(who, ':') = 0", ())
        k = person_seal.key_to_write(c) if plain else None
        if k:
            c.executemany("INSERT OR REPLACE INTO removed_slack (who, person, at) VALUES (?, ?, ?)",
                          [(person_seal.seal(k, w), person_seal.seal(k, p), at)
                           for w, p, at in plain])
            c.execute("DELETE FROM removed_slack WHERE instr(who, ':') = 0")
        if find_earlier and not _query(c, "SELECT 1 FROM removed_members_checked", ()):
            seen = {r[0] for table, col in _TRACES for r in _query(
                c, f"SELECT DISTINCT lower(trim({col})) FROM {table} WHERE {col} LIKE '%@%'", ())}
            here = {r[0] for r in _query(c, "SELECT lower(email) FROM users", ())}
            here |= {r[0] for r in _query(
                c, "SELECT lower(alias) FROM user_aliases WHERE lower(canonical) IN "
                   "(SELECT lower(email) FROM users)", ())}
            if here:            # no users at all: not a server people were removed from
                found = sorted(seen - here - kept)
                for e in found:
                    record(c, e)
                write_cutoffs(c, {person_key(a) for e in found
                                  for a in _addresses(c, e)}, time.time())
            c.execute("INSERT INTO removed_members_checked (at) VALUES (?)", (int(time.time()),))
        c.commit()
    finally:
        c.close()
    if found:
        log.warning("%d people without an account were signed in here before; they were "
                    "removed earlier and now need an admin's invite to come back", len(found))


def anybody(store: Any) -> bool:
    """Is there anybody on the list at all? Raises like ``refused``."""
    path = str(store) if isinstance(store, (str, os.PathLike)) else _path(store)
    if not os.path.exists(path):
        return False
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        return any(_query(c, f"SELECT 1 FROM {t} LIMIT 1", ())
                   for t in ("removed_members", "removed_slack"))
    finally:
        c.close()


def refused_here(email: str | None) -> bool:
    """``refused`` for code that was handed no store: this server's own."""
    from neo.core import paths
    return refused(paths.state_db_path(), email)


def refused(store: Any, email: str | None) -> bool:
    """Removed, and nobody let them back in? ``store`` is a Store or a path.
    Raises on a database that cannot be read: the caller must not guess."""
    e = (email or "").strip().lower()
    path = str(store) if isinstance(store, (str, os.PathLike)) else _path(store)
    if not e or not os.path.exists(path):
        return False
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        return listed(c, e) and not _has_account(c, e)
    finally:
        c.close()
