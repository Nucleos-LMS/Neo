"""iMessage store + outbox — the VPS side of the desktop iMessage bridge.

The Neo desktop app (Avery's Mac) relays Messages.app traffic here:
  inbound : desktop polls ~/Library/Messages/chat.db and POSTs new rows to
            /api/desktop/imessage/inbound (neo/web/routes/imessage.py), which
            calls record_messages().
  outbound: anything queued via queue_outbound() is picked up by the desktop
            app's outbox poll and sent through Messages.app via osascript.

Policy: inbound texts do NOT spawn tasks automatically —
they are recorded here so Neo can search/read them when asked. Only messages
Avery sends in his self-chat (texting his own handle = texting Neo) become
task turns, handled by the web app's route. Replies to ANYONE ELSE go through the
imessage DRAFT_CARD approval flow — queue_outbound is called by draft_send on
Avery's explicit Send tap, never directly by the brain.

Brain usage (read side):

    from neo.domain.imessages import recent_messages, search_messages, list_chats
    search_messages("lunch")          # across all stored texts
    recent_messages(chat_guid=...)       # one conversation, newest first
"""
from __future__ import annotations

import os
import re
import sqlite3
from neo.core.db_telemetry import connect as _db_connect  # writer-lock telemetry
import time
from pathlib import Path
from typing import Any

from neo.core import turn_send
from neo.core.env_guard import assert_can_send


from neo.core import paths as _paths

DB_PATH = Path(os.environ.get("IMESSAGE_DB") or _paths.data() / "imessage.db")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    guid TEXT UNIQUE,
    chat_guid TEXT,
    chat_identifier TEXT,
    chat_name TEXT,
    handle TEXT,
    is_from_me INTEGER DEFAULT 0,
    is_group INTEGER DEFAULT 0,
    is_self_chat INTEGER DEFAULT 0,
    service TEXT,
    body TEXT,
    sent_at INTEGER,
    received_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_guid, sent_at);
CREATE INDEX IF NOT EXISTS idx_messages_handle ON messages(handle, sent_at);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY,
    chat_guid TEXT,
    handle TEXT,
    body TEXT NOT NULL,
    status TEXT DEFAULT 'pending',
    error TEXT,
    created_at INTEGER,
    sent_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox(status, id);
-- Contact names for handles, sent by the owner's Mac (desktop/
-- imessage_contacts.js). handle is the RAW chat.db handle id, so it
-- joins messages.handle / chat_identifier exactly (case-insensitively).
CREATE TABLE IF NOT EXISTS contacts (
    owner TEXT NOT NULL,
    handle TEXT NOT NULL COLLATE NOCASE,
    name TEXT NOT NULL,
    device TEXT,
    updated_at INTEGER,
    PRIMARY KEY (owner, handle)
);
CREATE INDEX IF NOT EXISTS idx_contacts_handle ON contacts(handle);
"""


def _conn() -> sqlite3.Connection:
    conn = _db_connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.executescript(_SCHEMA)
    return conn


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


# ---------------------------------------------------------------------------
# Inbound recording
# ---------------------------------------------------------------------------

def record_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Insert relayed messages (idempotent by guid). Returns the subset that
    was actually NEW, with their normalized fields — the caller (the web app's route)
    uses that to decide which self-chat turns to dispatch."""
    now = int(time.time())
    new: list[dict[str, Any]] = []
    conn = _conn()
    try:
        for m in messages:
            guid = (m.get("guid") or "").strip()
            body = (m.get("text") or m.get("body") or "").strip()
            if not guid or not body:
                continue
            row = {
                "guid": guid,
                "chat_guid": (m.get("chat_guid") or "").strip(),
                "chat_identifier": (m.get("chat_identifier") or "").strip(),
                "chat_name": (m.get("chat_name") or "").strip(),
                "handle": (m.get("handle") or "").strip(),
                "is_from_me": 1 if m.get("is_from_me") else 0,
                "is_group": 1 if m.get("is_group") else 0,
                "is_self_chat": 1 if m.get("is_self_chat") else 0,
                "service": (m.get("service") or "").strip(),
                "body": body,
                "sent_at": int(m.get("ts") or now),
                "received_at": now,
            }
            cur = conn.execute(
                """INSERT OR IGNORE INTO messages
                   (guid, chat_guid, chat_identifier, chat_name, handle,
                    is_from_me, is_group, is_self_chat, service, body,
                    sent_at, received_at)
                   VALUES (:guid, :chat_guid, :chat_identifier, :chat_name,
                           :handle, :is_from_me, :is_group, :is_self_chat,
                           :service, :body, :sent_at, :received_at)""",
                row,
            )
            if cur.rowcount:
                new.append(row)
        conn.commit()
    finally:
        conn.close()
    return new


# ---------------------------------------------------------------------------
# Contact names
# ---------------------------------------------------------------------------

MAX_CONTACTS = 5000


def upsert_contacts(
    owner: str, device: str, contacts: list[dict[str, Any]], *, full: bool = False,
) -> dict[str, int]:
    """Store handle -> display name pairs for ``owner``, reported by ``device``.

    ``full=True`` means the list is that device's complete snapshot: rows the
    same device reported before and no longer reports are dropped (a deleted
    contact stops naming the handle). Rows from the owner's other devices are
    never touched. Returns counts only; names are never logged."""
    owner = (owner or "").strip().lower()
    device = (device or "").strip()
    if not owner:
        raise ValueError("owner required")
    now = int(time.time())
    seen: dict[str, tuple[str, str]] = {}
    for c in (contacts or [])[:MAX_CONTACTS]:
        if not isinstance(c, dict):
            continue
        handle = str(c.get("handle") or "").strip()[:320]
        name = re.sub(r"\s+", " ", str(c.get("name") or "")).strip()[:200]
        if handle and name:
            seen[handle.lower()] = (handle, name)
    conn = _conn()
    try:
        for handle, name in seen.values():
            conn.execute(
                """INSERT INTO contacts (owner, handle, name, device, updated_at)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(owner, handle) DO UPDATE SET
                     name=excluded.name, device=excluded.device,
                     updated_at=excluded.updated_at""",
                (owner, handle, name, device, now),
            )
        removed = 0
        if full:
            keep = set(seen)
            for r in conn.execute(
                "SELECT handle FROM contacts WHERE owner=? AND device=?",
                (owner, device),
            ).fetchall():
                if r["handle"].lower() not in keep:
                    conn.execute(
                        "DELETE FROM contacts WHERE owner=? AND handle=?",
                        (owner, r["handle"]),
                    )
                    removed += 1
        conn.commit()
    finally:
        conn.close()
    return {"upserted": len(seen), "removed": removed}


def contact_name(handle: str, *, owner: str | None = None) -> str | None:
    """Display name for one handle, or None."""
    if not (handle or "").strip():
        return None
    q = "SELECT name FROM contacts WHERE handle = ?"
    args: list[Any] = [handle.strip()]
    if owner:
        q += " AND owner = ?"
        args.append(owner.strip().lower())
    q += " ORDER BY updated_at DESC LIMIT 1"
    conn = _conn()
    try:
        r = conn.execute(q, args).fetchone()
        return r["name"] if r else None
    finally:
        conn.close()


def _name_sql(col: str, owner: str | None, args: list[Any]) -> str:
    """Correlated subquery naming ``col`` (a handle column); appends its bind
    args to ``args`` in order. Owner-scoped when an owner is given."""
    sql = f"(SELECT c.name FROM contacts c WHERE c.handle = {col}"
    if owner:
        sql += " AND c.owner = ?"
        args.append(owner.strip().lower())
    return sql + " ORDER BY c.updated_at DESC LIMIT 1)"


# ---------------------------------------------------------------------------
# Read side (for the brain)
# ---------------------------------------------------------------------------

def recent_messages(
    *, chat_guid: str | None = None, handle: str | None = None, limit: int = 50,
    owner: str | None = None,
) -> list[dict[str, Any]]:
    """Newest-first messages, optionally scoped to one chat or one handle.
    handle matches loosely (substring), so '+1415...' or a partial works.
    Each row carries ``contact_name`` (None when the handle is unnamed)."""
    args: list[Any] = []
    q = f"SELECT m.*, {_name_sql('m.handle', owner, args)} AS contact_name FROM messages m"
    conds = []
    if chat_guid:
        conds.append("chat_guid = ?")
        args.append(chat_guid)
    if handle:
        conds.append("(handle LIKE ? OR chat_identifier LIKE ?)")
        args += [f"%{handle}%", f"%{handle}%"]
    if conds:
        q += " WHERE " + " AND ".join(conds)
    q += " ORDER BY sent_at DESC LIMIT ?"
    args.append(max(1, min(int(limit), 500)))
    conn = _conn()
    try:
        return [dict(r) for r in conn.execute(q, args).fetchall()]
    finally:
        conn.close()


def search_messages(
    query: str, *, limit: int = 50, owner: str | None = None,
) -> list[dict[str, Any]]:
    """Substring search across stored texts (body, handle, chat name, and the
    sender's contact name, so "what did Jordan text me" finds Jordan's texts).
    Each row carries ``contact_name``."""
    like = f"%{(query or '').strip()}%"
    args: list[Any] = []
    name_col = _name_sql("m.handle", owner, args)
    owner_cond = ""
    if owner:
        owner_cond = " AND owner = ?"
    q = (f"SELECT m.*, {name_col} AS contact_name FROM messages m"
         " WHERE m.body LIKE ? OR m.handle LIKE ? OR m.chat_name LIKE ?"
         " OR m.handle IN (SELECT handle FROM contacts WHERE name LIKE ?"
         f"{owner_cond})"
         " ORDER BY m.sent_at DESC LIMIT ?")
    args += [like, like, like, like]
    if owner:
        args.append(owner.strip().lower())
    args.append(max(1, min(int(limit), 500)))
    conn = _conn()
    try:
        return [dict(r) for r in conn.execute(q, args).fetchall()]
    finally:
        conn.close()


def list_chats(limit: int = 30, *, owner: str | None = None) -> list[dict[str, Any]]:
    """Distinct conversations, most recently active first. A 1:1 chat's
    ``contact_name`` names its counterpart (chat_identifier is the handle);
    group chats get None."""
    args: list[Any] = []
    name_col = _name_sql("g.chat_identifier", owner, args)
    q = f"""SELECT g.*, {name_col} AS contact_name FROM (
               SELECT chat_guid, chat_identifier, chat_name,
                      MAX(is_group) AS is_group, MAX(is_self_chat) AS is_self_chat,
                      MAX(sent_at) AS last_at, COUNT(*) AS n
               FROM messages GROUP BY chat_guid) g
            ORDER BY g.last_at DESC LIMIT ?"""
    args.append(max(1, min(int(limit), 200)))
    conn = _conn()
    try:
        return [dict(r) for r in conn.execute(q, args).fetchall()]
    finally:
        conn.close()


_REACHABLE = re.compile(r"\+?[0-9][0-9 ().\-]{2,}|[^\s@<>,;]+@[^\s@<>,;]+")


def destination(meta: dict[str, Any]) -> tuple[str, str]:
    """(chat_guid, handle) a text card sends to; exactly one is set, or neither.

    The Mac uses the conversation when there is one, so a handle beside it is
    not where the text goes. ``to`` is a name for people: it counts only when
    it is itself a phone number or an email address."""
    guid = str(meta.get("chat_guid") or "").strip()
    if guid:
        return guid, ""
    handle = str(meta.get("handle") or "").strip()
    if not handle:
        to = meta.get("to")
        if isinstance(to, (list, tuple)) and len(to) == 1:
            to = to[0]
        to = to.strip() if isinstance(to, str) else ""
        handle = to if _REACHABLE.fullmatch(to) else ""
    return "", handle


def destination_label(meta: dict[str, Any], *, owner: str | None = None) -> str:
    """Where a text card really goes, for a person to read: the number or
    address (with the name ``owner``'s own contacts give it), or the group and
    who is in it. Never the name the card was written with."""
    def person(handle: str) -> str:
        name = contact_name(handle, owner=owner) if owner else None
        return f"{name} ({handle})" if name else handle

    guid, handle = destination(meta)
    if not guid:
        return person(handle) if handle else ""
    parts = guid.split(";", 2)
    if len(parts) == 3 and parts[1] == "-" and parts[2]:
        return person(parts[2])
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT handle, chat_name FROM messages WHERE chat_guid = ? "
            "ORDER BY sent_at DESC, id DESC", (guid,)).fetchall()
    finally:
        conn.close()
    who = list(dict.fromkeys(r["handle"] for r in rows if r["handle"]))
    name = next((r["chat_name"] for r in rows if r["chat_name"]), "")
    label = f"Group “{name}”" if name else "Group conversation"
    if not who:
        return f"{label} ({parts[-1]})"
    more = f" and {len(who) - 8} more" if len(who) > 8 else ""
    return f"{label}: {', '.join(person(h) for h in who[:8])}{more}"


# ---------------------------------------------------------------------------
# Outbox (desktop app drains this)
# ---------------------------------------------------------------------------

def send_denial(person: str | None) -> str | None:
    """Why ``person`` may not text through this channel, None when they may.

    There is one outbox and one paired Mac drains it: the primary user's. A
    text queued by anyone else would leave from the primary user's own number
    and account, as them."""
    from neo.core import connections  # noqa: WPS433
    owner = connections._primary()  # noqa: SLF001
    if owner and (person or "").strip() and \
            connections.canonical_user(email=person) == owner:
        return None
    return ("Texts leave from one person's own phone account"
            + (f": {connections._person_label(owner)}'s. Only they can send "  # noqa: SLF001
               "this card." if owner else ", and nobody has set one up."))


def queue_outbound(
    *, body: str, chat_guid: str | None = None, handle: str | None = None,
) -> int:
    """Queue a message for the Mac to send. Target is a chat_guid (existing
    conversation, incl. groups) or a bare handle (starts a 1:1). Returns the
    outbox row id. Callers are responsible for the approval discipline —
    only the self-chat mirror and draft_send's approved cards call this."""
    # An outbox row IS the send: the paired Mac drains this table and
    # delivers. Guarding at the INSERT is the only chokepoint that exists on
    # this side of the bridge.
    if turn_send.in_turn():
        raise PermissionError("Neo's task can not send texts. Put it on an imessage card; "
                              "the person's Send sends it")
    assert_can_send("imessage")
    if not (body or "").strip():
        raise ValueError("empty body")
    if not (chat_guid or handle):
        raise ValueError("need chat_guid or handle")
    conn = _conn()
    try:
        cur = conn.execute(
            "INSERT INTO outbox (chat_guid, handle, body, created_at) VALUES (?,?,?,?)",
            (chat_guid or "", handle or "", body.strip(), int(time.time())),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def pending_outbound(limit: int = 10) -> list[dict[str, Any]]:
    conn = _conn()
    try:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM outbox WHERE status='pending' ORDER BY id LIMIT ?",
                (max(1, min(int(limit), 50)),),
            ).fetchall()
        ]
    finally:
        conn.close()


def mark_outbound(row_id: int, *, ok: bool, error: str = "") -> None:
    conn = _conn()
    try:
        conn.execute(
            "UPDATE outbox SET status=?, error=?, sent_at=? WHERE id=?",
            ("sent" if ok else "failed", error[:500], int(time.time()), int(row_id)),
        )
        conn.commit()
    finally:
        conn.close()


def was_recently_sent(body: str, *, window_s: int = 900) -> bool:
    """Loop guard: True if an outbox row with this (normalized) body went out
    recently — such an is_from_me relay is Neo's own send echoing back off
    chat.db, not a fresh instruction from Avery."""
    target = _norm(body)
    if not target:
        return False
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT body FROM outbox WHERE sent_at > ? AND status IN ('sent','pending')",
            (int(time.time()) - window_s,),
        ).fetchall()
        return any(_norm(r["body"]) == target for r in rows)
    finally:
        conn.close()
