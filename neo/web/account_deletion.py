"""Delete my account: what goes, what is handed over, and in which order.

A person deletes only THEMSELVES: every function here works on ``people``,
built by ``whoami`` from the signed-in session's own address.

``begin`` locks the account in one transaction (the users row goes, the
address is refused at sign-in) and ends every session. From then on nothing
can act as the person: turn tokens, job credentials and paired devices all
resolve through the users row or are dropped with it. ``run`` then removes
their things in the background and may be repeated: each step looks at what
is still there, so a restart in the middle just carries on
(``resume`` from the app's sweep loop).
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

from neo.core import deleted_accounts, web_sessions
from neo.core.db_telemetry import connect as _db_connect
from neo.web.cut_access import unpair_devices

log = logging.getLogger("neo.account_deletion")

CONFIRM_WORD = "DELETE"
FORMER = "Former member"
SUPER_ROLES = ("super_admin", "owner")
# A second pass this long after: catches late writes, and by then every app
# token the first pass cut off (12 h at most) has expired by itself.
SETTLE_SECS = 13 * 3600
MAX_ATTEMPTS = 20

# Rows that are the person's own: gone with them.
DELETE_ROWS: dict[str, tuple[str, ...]] = {
    "access_requests": ("requester", "owner"),
    "ai_consent": ("user_email",),            # what they agreed to share with AI companies
    "app_standing_runs": ("requester",),      # their standing yes to an app
    "app_store_installs": ("installer",),
    "app_threads": ("viewer",),
    "app_ui_data": ("owner_email",),
    "attachment_public_shares": ("created_by",),
    "bot_arcs": ("owner_email",), "bot_events": ("owner_email",),
    "bot_memory": ("owner_email",), "bot_rhythms": ("owner_email",),
    "bot_rounds": ("owner_email",), "bot_team": ("owner_email",),
    "bots": ("owner_email",),
    "browser_device_picks": ("email",),
    "browser_signin_devices": ("email",),
    "connection_borrow_requests": ("requester_email", "owner_email"),
    "connection_grants": ("owner_email", "borrower_email"),
    "device_shares": ("email",),
    "devices": ("owner_email",),
    "draft_materializations": ("viewer_email",),
    "email_reply_watches": ("owner_email",),
    "guest_links": ("email",),
    # What waited for their yes, and what they said yes to: address, text, files.
    "held_sends": ("requester",),
    "inflight_turns": ("requester",),
    "message_feedback": ("rater",),
    "message_reactions": ("reactor",),
    "notifications": ("user_email",),
    "org_app_owners": ("email",),
    "org_app_shares": ("email",),
    "org_group_members": ("email",),
    "org_invites": ("email",),
    "org_skills": ("owner_email",),
    "password_reset_tokens": ("email",),
    "pending_email_sends": ("requester", "owner"),
    "personal_accounts": ("email",),
    "personal_ai_keys": ("email",),
    "personal_signup_codes": ("identifier",),
    "phone_verify_codes": ("email",),
    "push_subscriptions": ("user_email",),
    "readai_meetings": ("owner_email",),
    "reminders": ("user_email",),
    "removed_stray_primaries": ("email",),
    "scheduled_draft_sends": ("created_by",),
    "scope_violations": ("owner_email",),
    "skills_disabled": ("user_email",),
    "sms_inbound": ("email",),
    "sms_threads": ("email",),
    "tab_owners": ("requester", "owner"),
    "task_continuations": ("user_email",),
    "task_reads": ("user_email",),
    "task_shares": ("email",),
    "triage_items": ("owner_email",),
    "user_aliases": ("alias", "canonical"),
    "user_passwords": ("email",),
    "user_phones": ("email",),
    "user_seat_auth": ("user_email",),
    "user_settings": ("user_email",),
    "vault_entry_shares": ("email",),
    # Cards and suggestions only the leaver could see, in anybody's thread.
    "vulcan_thread_messages": ("audience",),
    "web_calls": ("owner_email",),
}

# Task-keyed rows the ordinary thread purge leaves behind.
TASK_ROWS: dict[str, str] = {
    "access_requests": "task_number", "app_threads": "task_number",
    "attachment_public_shares": "task_number", "guest_links": "task_number",
    "inflight_turns": "task_number", "message_edits": "task_number",
    "message_feedback": "task_number", "message_reactions": "task_number",
    "notifications": "task_number", "phoenix_emotions": "task_number",
    "phoenix_lineage": "child_task", "sms_inbound": "task_number",
    "sms_threads": "task_number", "tab_owners": "task_number",
    "task_continuations": "task_number", "turn_timings": "task_number",
    "held_sends": "task_number",
    "slack_app_bindings": "task_number", "device_commands": "task_number",
}
THREAD_ROWS: dict[str, str] = {
    "threads": "thread_ts", "thread_summaries": "thread_key",
    "teams_thread_ctx": "thread_ts", "thread_channels": "thread_key",
    "confirmation_threads": "group_thread_key",
    "pending_email_sends": "thread_ts", "pending_placeholders": "thread_ts",
    "pending_shares": "thread_ts",
}

# "How many codes went to this address today": kept until the second pass, or
# deleting an account would also reset its sending limit.
LATE_ROWS: dict[str, str] = {
    "personal_signup_sends": "identifier", "phone_verify_sends": "number",
}

# Handled by name in the code below, or holding no address at all.
SPECIAL = {"users", "tasks", "org_apps", "turn_users", "app_token_revocations",
           "session_cutoffs", "deleted_accounts", "account_deletions"}

# Every other column that can name a person. The row belongs to somebody else
# (a message in their thread, an audit line, "who changed this"), so it stays
# and only the name goes.
_NAME_COLS = {"alias", "canonical", "author", "principal", "audience", "viewer",
              "requester", "owner", "editor", "rater", "reactor", "installer",
              "actor", "caller", "initiator", "sender", "env_principal",
              "user_id", "requester_id", "owner_id", "identifier"}


def names_a_person(col: str) -> bool:
    c = col.lower()
    return c in _NAME_COLS or c.endswith("_by") or "email" in c


# --- small helpers ---------------------------------------------------------

def _db(store: Any) -> sqlite3.Connection:
    c = _db_connect(web_sessions._path(store), timeout=20)
    c.execute("PRAGMA busy_timeout=20000")
    c.row_factory = sqlite3.Row
    return c


def _marks(vals) -> str:
    return ",".join("?" * len(vals))


def _tables(c: sqlite3.Connection) -> dict[str, list[str]]:
    out = {}
    for (n,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' "
                          "AND sql NOT LIKE 'CREATE VIRTUAL%'").fetchall():
        if n.startswith("sqlite_") or "_fts" in n:
            continue
        out[n] = [r[1] for r in c.execute(f'PRAGMA table_info("{n}")')]
    return out


def _tx(store: Any, fn: Callable[[sqlite3.Connection], Any]) -> Any:
    c = _db(store)
    try:
        c.execute("BEGIN IMMEDIATE")
        out = fn(c)
        c.commit()
        return out
    except BaseException:
        c.rollback()
        raise
    finally:
        c.close()


def whoami(store: Any, email: str) -> dict:
    """The person behind a signed-in address: that address, plus login
    aliases of it that are not an account of their own."""
    e = (email or "").strip().lower()
    if not e:
        raise ValueError("email required")
    c = _db(store)
    try:
        emails, ids, names, phones = [e], [], [], []
        try:
            for (a,) in c.execute("SELECT lower(alias) FROM user_aliases "
                                  "WHERE lower(canonical) = ?", (e,)).fetchall():
                # "alex", learned from a chat profile, is a nickname other
                # people have too; only an address says who somebody is.
                if "@" in a and a not in emails and not c.execute(
                        "SELECT 1 FROM users WHERE email = ?", (a,)).fetchone():
                    emails.append(a)
        except sqlite3.OperationalError:
            pass
        row = c.execute("SELECT id, name FROM users WHERE email = ?", (e,)).fetchone()
        if row:
            ids = [row["id"]] if row["id"] else []
            names = [row["name"]] if (row["name"] or "").strip() else []
        try:
            phones = [r[0] for r in c.execute(
                f"SELECT number FROM user_phones WHERE lower(email) IN ({_marks(emails)})",  # noqa: S608
                emails)]
        except sqlite3.OperationalError:
            pass
        return {"emails": emails, "user_ids": ids, "names": names, "phones": phones}
    finally:
        c.close()


def _primary(store: Any) -> str:
    from neo.core import org_config
    return org_config.primary_user_email(db=store)


def _blocker(c: sqlite3.Connection, people: dict, primary: str) -> str | None:
    """Why this account may not be deleted now, or None."""
    me = people["emails"]
    if primary and primary in me:
        return "main_owner"
    row = c.execute("SELECT role, is_primary FROM users WHERE email = ?",
                    (me[0],)).fetchone()
    if not row:
        return None
    if not primary and row["is_primary"]:
        return "main_owner"
    if (row["role"] or "").strip().lower() in SUPER_ROLES:
        left = c.execute(
            f"SELECT COUNT(*) FROM users WHERE lower(role) IN ('super_admin','owner')"  # noqa: S608
            f" AND last_seen_at IS NOT NULL AND email NOT IN ({_marks(me)})", me).fetchone()[0]
        if not left:
            return "last_owner"
    return None


def _member(c: sqlite3.Connection, email: str | None, me: list[str]) -> bool:
    """A current colleague (not a guest, not the leaver)."""
    e = (email or "").strip().lower()
    if not e or e in me:
        return False
    row = c.execute("SELECT role FROM users WHERE email = ?", (e,)).fetchone()
    return bool(row) and (row["role"] or "").strip().lower() != "guest"


def _heir(c: sqlite3.Connection, me: list[str], primary: str) -> str | None:
    if _member(c, primary, me):
        return primary
    row = c.execute(
        f"SELECT email FROM users WHERE lower(role) IN ('super_admin','owner','admin')"  # noqa: S608
        f" AND email NOT IN ({_marks(me)}) ORDER BY is_primary DESC,"
        f" (lower(role) = 'admin'), created_at LIMIT 1", me).fetchone()
    return row["email"] if row else None


def _threads(c: sqlite3.Connection, me: list[str]) -> tuple[list[int], dict[int, str]]:
    """(threads that go, {thread: colleague it is handed to})."""
    own = [r[0] for r in c.execute(
        f"SELECT task_number FROM tasks WHERE lower(owner_email) IN ({_marks(me)})"  # noqa: S608
        " ORDER BY task_number", me)]
    gone, handed = [], {}
    for tn in own:
        shares = c.execute("SELECT email FROM task_shares WHERE task_number = ? "
                           "ORDER BY created_at, email", (tn,)).fetchall()
        to = next((s["email"].lower() for s in shares if _member(c, s["email"], me)), None)
        if to:
            handed[tn] = to
        else:
            gone.append(tn)
    return gone, handed


def _apps(c: sqlite3.Connection, me: list[str], primary: str) -> tuple[list[str], dict[str, str]]:
    """(apps that go, {app: who it is handed to})."""
    try:
        own = c.execute(
            f"SELECT slug, visibility FROM org_apps WHERE"  # noqa: S608
            f" lower(COALESCE(NULLIF(owner_email,''), created_by)) IN ({_marks(me)})"
            " ORDER BY slug", me).fetchall()
    except sqlite3.OperationalError:
        return [], {}
    have = _tables(c)

    def emails(table: str, slug: str) -> list[str]:
        if table not in have:
            return []
        return [r["email"].lower() for r in c.execute(
            f"SELECT email FROM {table} WHERE slug = ? ORDER BY created_at, email",  # noqa: S608
            (slug,))]

    gone, handed = [], {}
    for a in own:
        slug = a["slug"]
        co = next((e for e in emails("org_app_owners", slug) if _member(c, e, me)), None)
        used = (a["visibility"] or "private") != "private" or any(
            e not in me and c.execute("SELECT 1 FROM users WHERE email = ?", (e,)).fetchone()
            for e in emails("org_app_shares", slug))
        if not used and "org_app_group_shares" in have and "org_group_members" in have:
            used = c.execute(
                "SELECT 1 FROM org_app_group_shares s JOIN org_group_members m"
                f" ON m.group_id = s.group_id WHERE s.slug = ? AND lower(m.email) NOT IN ({_marks(me)})",  # noqa: S608
                (slug, *me)).fetchone() is not None
        to = co or (_heir(c, me, primary) if used else None)
        if to:
            handed[slug] = to
        else:
            gone.append(slug)
    return gone, handed


# --- the preview -----------------------------------------------------------

def _count(c: sqlite3.Connection, have: dict, table: str, col: str, me: list[str],
           extra: str = "") -> int:
    if table not in have:
        return 0
    return c.execute(f"SELECT COUNT(*) FROM {table} WHERE lower({col}) IN ({_marks(me)})"  # noqa: S608
                     + extra, me).fetchone()[0]


def _conn_dirs(people: dict) -> list[Path]:
    from neo.core import connections
    base = connections._users_dir()
    out = []
    for e in people["emails"]:
        d = connections.user_creds_dir(e)
        # Exactly one level under users/, so an odd address can never point
        # this at the shared folder or at somebody else's.
        if d.parent == base and d.name == e and e not in (".", "..") and "/" not in e:
            out.append(d)
    return out


def preview(store: Any, email: str) -> dict:
    """What deleting this account would do. Reads only."""
    from neo.core import integrations_registry, vault
    people = whoami(store, email)
    me, primary = people["emails"], _primary(store)
    c = _db(store)
    try:
        have = _tables(c)
        gone, handed = _threads(c, me)
        apps_gone, apps_handed = _apps(c, me, primary)
        counts = {
            "threads": len(gone), "threads_handed_over": len(handed),
            "apps": len(apps_gone), "apps_handed_over": len(apps_handed),
            "devices": _count(c, have, "devices", "owner_email", me),
            "reminders": _count(c, have, "reminders", "user_email", me,
                                " AND status = 'pending'"),
        }
        from neo.web import owner_handover
        blocker = "handing_over" if owner_handover.under_way(c) else _blocker(c, people, primary)
    finally:
        c.close()
    counts["saved_logins"] = (sum(len(vault.list_entries(owner=e)) for e in me)
                              if vault.is_provisioned() else 0)
    counts["connections"] = sum(
        1 for d in _conn_dirs(people) if d.is_dir()
        for f in d.iterdir() if f.is_file() and f.suffix == ".json")
    counts["disconnected"] = sum(
        1 for f in integrations_registry.set_aside_of(me) if ".flag" not in f.name)
    return {"email": me[0], "counts": counts, "blocked": blocker,
            "handed_to": sorted(set(handed.values()) | set(apps_handed.values()))}


# --- the lock --------------------------------------------------------------

class Blocked(Exception):
    pass


def begin(store: Any, email: str) -> str:
    """Lock the account and end every sign-in. Returns the deletion's id.

    Raises ``Blocked`` (nothing changed) when ownership has to move first.
    The check and the lock share one write transaction, so two last owners
    pressing the button together cannot both get through."""
    people = whoami(store, email)
    primary = _primary(store)
    deleted_accounts.prepare(store)
    web_sessions.prepare(store)

    def lock(c: sqlite3.Connection) -> str:
        # Not from memory: the main owner may have changed a second ago, in
        # another process.
        from neo.web import owner_handover
        if owner_handover.under_way(c):
            raise Blocked("handing_over")
        why = _blocker(c, people, primary) or (
            "main_owner" if owner_handover.named_main(c) in people["emails"] else None)
        if why:
            raise Blocked(why)
        # Kept for ``_step_logins``, which runs when the role is gone.
        people["super_admin"] = any(
            (row[0] or "").strip().lower() in SUPER_ROLES
            for e in people["emails"]
            for row in c.execute("SELECT role FROM users WHERE email = ?", (e,)))
        did = deleted_accounts.record(c, people, deleted_accounts.now())
        for e in people["emails"]:
            c.execute("DELETE FROM users WHERE email = ?", (e,))
            c.execute("INSERT INTO session_cutoffs (who, before) VALUES (?, ?) "
                      "ON CONFLICT(who) DO UPDATE SET before = MAX(before, excluded.before)",
                      (web_sessions.person_key(e), time.time()))
        return did

    did = _tx(store, lock)
    log.info("account deletion %s: locked", did)
    # Each of these is repeated by ``run``; here they take effect at once.
    for name, step in (("sessions", lambda: web_sessions.end_everywhere(store, people["emails"])),
                       ("access", lambda: _drop_access(store, people))):
        try:
            step()
        except Exception:  # noqa: BLE001 - the clean-up retries it
            log.exception("account deletion %s: %s", did, name)
    return did


def _drop_access(store: Any, people: dict, *, first: bool = True) -> None:
    """Everything that could still act as the person."""
    from neo.core import passwords
    from neo.domain import org_apps
    for e in people["emails"]:
        passwords.clear_password(e, db=store)
        if first:
            org_apps.revoke_app_tokens(e)
    unpair_devices(people["emails"])


# --- the clean-up ----------------------------------------------------------

def _transcripts(ws: Path) -> list[Path]:
    from neo.core import paths
    cfg = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    d = Path(cfg) / "projects" / paths.claude_project_key(str(ws))
    return [d] if d.is_dir() else []


def _unqueue_jobs(tasks: list[int]) -> int:
    """Take these threads' not-yet-started background jobs out of the queue."""
    from tools import detach
    n = 0
    sp = detach._spool_dir()
    if not tasks or not sp.is_dir():
        return 0
    want = set(tasks)
    for f in sp.glob("*.json"):
        try:
            jd = Path(json.loads(f.read_text()).get("job_dir") or "/nonexistent")
            tn = json.loads((jd / "job.json").read_text()).get("task_number")
            if int(tn or 0) in want:
                f.unlink(missing_ok=True)
                n += 1
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return n


def _step_threads(store: Any, people: dict, grace: float, did: str) -> dict:
    from neo.web import task_lifecycle as tl
    base = getattr(store, "_base", None) or store
    c = _db(store)
    try:
        gone, handed = _threads(c, people["emails"])
    finally:
        c.close()
    _unqueue_jobs(gone + list(handed))
    for tn in gone + list(handed):   # stop everything first, then remove
        task = base.get_task(tn)
        if task and tl.kill_task_processes(
                tn, tl.workspace_for(base, task), grace=grace).get("scan_failed"):
            raise RuntimeError("could not see what is still running")
    _remove_folders(store, people, did, [])    # left by an earlier pass
    kept = 0
    for tn, to in handed.items():
        def move(c, tn=tn, to=to):
            c.execute("UPDATE tasks SET owner_email = ?, self_driving = 0 WHERE task_number = ?",
                      (to, tn))
            c.execute("UPDATE threads SET owner_email = ? WHERE thread_ts ="
                      " (SELECT thread_ts FROM tasks WHERE task_number = ?)", (to, tn))
            c.execute("DELETE FROM task_shares WHERE task_number = ? AND lower(email) = ?",
                      (tn, to))
        _tx(store, move)
    for tn in gone:
        task = base.get_task(tn)
        if not task:
            continue
        ws = tl.workspace_for(base, task)
        key = task.get("thread_ts")
        ours = bool(ws) and tl._workspace_is_purgeable(ws)
        kept += bool(ws and ws.exists() and not ours)
        # Before the rows: they are the only thing that says where it is.
        _remove_folders(store, people, did, [ws, *_transcripts(ws)] if ours else [])

        def extra(c, tn=tn, key=key):
            have = _tables(c)
            if {"guest_links", "guest_link_codes"} <= set(have):
                c.execute("DELETE FROM guest_link_codes WHERE jti_sha IN "
                          "(SELECT jti_sha FROM guest_links WHERE task_number = ?)", (tn,))
            for t, col in TASK_ROWS.items():
                if t in have:
                    c.execute(f"DELETE FROM {t} WHERE {col} = ?", (tn,))  # noqa: S608
            if key:
                for t, col in THREAD_ROWS.items():
                    if t in have:
                        c.execute(f"DELETE FROM {t} WHERE {col} = ?", (key,))  # noqa: S608
        _tx(store, extra)
        tl.purge_task(base, task, grace=0)
    out = {"threads": len(gone), "threads_handed_over": len(handed)}
    if kept:    # an unusual place: never removed by a button, so say so
        log.error("account deletion %s: %d folder(s) in an unusual place stay", did, kept)
        out["folders_left"] = kept
    return out


def _remove_folders(store: Any, people: dict, did: str, more: list[Path]) -> None:
    """Remove these, and any an earlier try could not. What will not go is
    written down first, so it is tried again after its thread is gone."""
    before = list(people.get("folders") or [])
    left = []
    for d in dict.fromkeys([*before, *map(str, more)]):
        p = Path(d)
        if not p.is_dir() or p.is_symlink():
            continue
        try:
            shutil.rmtree(p)
        except OSError as e:
            log.warning("account deletion %s: a folder would not go: %s",
                        did, type(e).__name__)
            left.append(d)
    if left != before:
        people["folders"] = left
        deleted_accounts.update(store, did, people_json=json.dumps(people))


def _step_apps(store: Any, people: dict) -> dict:
    from neo.domain import org_apps
    c = _db(store)
    try:
        gone, handed = _apps(c, people["emails"], _primary(store))
    finally:
        c.close()
    for slug, to in handed.items():
        def move(c, slug=slug, to=to):
            c.execute("UPDATE org_apps SET owner_email = ? WHERE slug = ?", (to, slug))
            c.execute("DELETE FROM org_app_owners WHERE slug = ? AND lower(email) = ?",
                      (slug, to))
        # What the app was ALLOWED to do was the leaver's yes. Carried
        # over, their code would run with the new owner's access unasked.
        _tx(store, lambda c, slug=slug: c.execute(
            "DELETE FROM org_app_permissions WHERE slug = ?", (slug,)))
        org_apps._bump_registry_cache()
        _apply_permissions(slug)     # before the move: a failure is tried again
        _tx(store, move)
        org_apps._bump_registry_cache()
    for slug in gone:
        if (org_apps.get_spec(slug) or {}).get("kind") == "service":
            from neo.domain import app_service
            try:
                app_service.remove(slug)
            except Exception:  # noqa: BLE001 - its record still has to go
                log.exception("account deletion: could not stop the app %s", slug)
        org_apps.remove_app(slug)
    return {"apps": len(gone), "apps_handed_over": len(handed)}


def _apply_permissions(slug: str) -> None:
    """A running service was started with what it was allowed then."""
    from neo.domain import app_service, org_apps
    spec = org_apps.get_spec(slug) or {}
    if spec.get("kind") != "service" or "host_loopback" not in (spec.get("permissions") or []):
        return
    try:
        if app_service.restart(slug, wait=False).get("ok", True):
            return
    except Exception:  # noqa: BLE001 - then it must not run at all
        log.exception("account deletion: could not restart the app %s", slug)
    if not app_service.stop(slug):
        raise RuntimeError(f"the app {slug} still runs with its old permissions")


def _step_logins(people: dict) -> dict:
    from neo.core import app_secrets, vault, vault_shares
    n = 0
    if vault.is_provisioned():
        for e in people["emails"]:
            for entry in vault.list_entries(owner=e):
                # Only a super admin's counts as the server's. Anybody can give
                # a login of their own such a name; left without an owner it
                # would start to count.
                if people.get("super_admin") and app_secrets.is_system_label(entry.get("label")):
                    vault.disown(entry["id"])    # everyone's sign-in runs on it
                    continue
                vault.delete_entry(entry["id"])
                vault_shares.forget_entry(entry["id"])
                n += 1
    return {"saved_logins": n}


def _step_files(people: dict) -> dict:
    from neo.core import connections, integrations_registry, voice_sessions
    n = integrations_registry.remove_set_aside(people["emails"])
    for d in _conn_dirs(people):
        if d.is_symlink() or not d.is_dir():
            continue
        n += sum(1 for f in d.iterdir() if f.is_file() and f.suffix == ".json")
        shutil.rmtree(d)
    data = connections._load_identity()
    keep = {}
    for k, rec in data.items():
        if k in people["emails"]:
            continue
        if isinstance(rec, dict) and set(rec.get("aliases") or []) & set(people["emails"]):
            rec = {**rec, "aliases": [a for a in rec["aliases"] if a not in people["emails"]]}
        keep[k] = rec
    if keep != data:
        connections._save_identity(keep)
    for e in people["emails"]:
        d = voice_sessions.SessionStore(e).user_dir
        if d.is_dir() and not d.is_symlink():
            shutil.rmtree(d)
    _phone_book(people)
    from neo.web.routes import api
    api._trail_disk_clear()
    return {"connections": n}


def _phone_book(people: dict) -> None:
    from neo.domain import imessages
    if not Path(imessages.DB_PATH).exists():
        return
    c = imessages._conn()
    try:
        c.execute(f"DELETE FROM contacts WHERE lower(owner) IN ({_marks(people['emails'])})",  # noqa: S608
                  people["emails"])
        c.commit()
    except sqlite3.OperationalError as e:
        if "no such table" not in str(e):
            raise
    finally:
        c.close()


def _step_rows(store: Any, people: dict, *, second: bool = False) -> dict:
    me = people["emails"]
    c = _db(store)
    try:
        have = _tables(c)
    finally:
        c.close()
    out = {"reminders": 0}

    def own(table: str, col: str) -> None:
        def go(c):
            return c.execute(f"DELETE FROM {table} WHERE lower({col}) IN ({_marks(me)})",  # noqa: S608
                             me).rowcount
        n = _tx(store, go)
        if table in out:
            out[table] += max(n, 0)

    for table, cols in DELETE_ROWS.items():
        for col in cols:
            if col in have.get(table, ()):
                own(table, col)
    ids = [i.lower() for i in me + people["phones"]]
    for table, col in (*LATE_ROWS.items(), ("personal_signup_codes", "identifier"),
                       ("phone_verify_codes", "number")):
        if table in have and (second or table not in LATE_ROWS):
            _tx(store, lambda c, t=table, k=col: c.execute(
                f"DELETE FROM {t} WHERE lower({k}) IN ({_marks(ids)})", ids))  # noqa: S608
    if "turn_users" in have:
        # The system account their turns ran as is never given to a second
        # person, so its row stays, under a name that says nothing.
        _tx(store, lambda c: [c.execute(
            "UPDATE OR REPLACE turn_users SET requester = ? WHERE lower(requester) = ?",
            ("deleted:" + web_sessions.person_key(e)[:16], e)) for e in me])
    who = [w.lower() for w in me + people["user_ids"]]
    for table, cols in have.items():
        if table in SPECIAL or table in LATE_ROWS:
            continue
        for col in cols:
            if names_a_person(col):
                _anonymise(store, table, col, who)
    if "held_send_files" in have:   # they hang on the send, not on a person
        _tx(store, lambda c: c.execute(
            "DELETE FROM held_send_files WHERE send_id NOT IN (SELECT id FROM held_sends)"))
    if "org_apps" in have:   # who first made an app that now has another owner
        _tx(store, lambda c: _forget_maker(c, me, "app_service_data" in have))
    _author_names(store, people)
    return out


def _forget_maker(c: sqlite3.Connection, me: list[str], claims: bool) -> None:
    whose = (f"lower(created_by) IN ({_marks(me)}) AND COALESCE(owner_email, '') != ''"
             f" AND lower(owner_email) NOT IN ({_marks(me)})")
    if claims:
        # A service app proves its data is its own by who made it and when
        # (app_leftovers._look). Both sides change together, or the colleague
        # who has the app now would be refused its data.
        c.execute(
            "UPDATE app_service_data SET registration = ? || '|' || (SELECT COALESCE(created_at, 0)"  # noqa: S608
            " FROM org_apps a WHERE a.slug = app_service_data.slug)"
            " WHERE registration = (SELECT COALESCE(a.created_by, '') || '|' ||"
            " COALESCE(a.created_at, 0) FROM org_apps a WHERE a.slug = app_service_data.slug"
            f" AND {whose})", [FORMER, *me, *me])
    c.execute(f"UPDATE org_apps SET created_by = ? WHERE {whose}",  # noqa: S608
              [FORMER, *me, *me])


def _anonymise(store: Any, table: str, col: str, who: list[str]) -> None:
    c = _db(store)
    try:
        found = c.execute(f'SELECT 1 FROM "{table}" WHERE lower("{col}") IN ({_marks(who)}) LIMIT 1',  # noqa: S608
                          who).fetchone()
    finally:
        c.close()
    if not found:
        return

    def go(c):
        c.execute(f'UPDATE OR IGNORE "{table}" SET "{col}" = ? WHERE lower("{col}") IN ({_marks(who)})',  # noqa: S608
                  [FORMER, *who])
        # Left over only where the address is the row's KEY: it is about them.
        c.execute(f'DELETE FROM "{table}" WHERE lower("{col}") IN ({_marks(who)})', who)  # noqa: S608
    _tx(store, go)


def _author_names(store: Any, people: dict) -> None:
    """Messages from chat apps carry a display name, not an address. People
    choose that name themselves, so it never reaches a row Neo wrote."""
    from neo.core.workspace_guard import safe_channel_author
    for name in people["names"]:
        if safe_channel_author(name, None) != name:
            continue    # "echo", "reminder", an address: never stored for a person
        def go(c, name=name):
            if c.execute("SELECT 1 FROM users WHERE lower(name) = lower(?)", (name,)).fetchone():
                return   # a colleague has the same name
            c.execute("UPDATE vulcan_thread_messages SET author = ? WHERE author = ?"
                      " AND source IN ('slack', 'teams')", (FORMER, name))
        _tx(store, go)


_running = threading.Lock()


def run(store: Any, did: str, *, grace: float = 6.0) -> bool:
    """Clean up after one deletion. True when this pass got through."""
    with _running:
        d = deleted_accounts.get(store, did)
        if not d or d["state"] == "done":
            return True
        people = {"user_ids": [], "names": [], "phones": [], **d["people"]}
        if not people["emails"]:
            return True
        second = d["state"] in ("settling", "sweeping")
        if d["state"] == "settling" and not _claim_second(store, did, people["emails"]):
            _finish(store, d)   # invited back meanwhile: what is there now is new
            return True
        deleted_accounts.update(store, did, attempts=d["attempts"] + 1)
        counts, ok = dict(d["counts"]), True
        for name, step in (
            ("sessions", lambda: web_sessions.end_everywhere(store, people["emails"])),
            ("access", lambda: _drop_access(store, people, first=not second)),
            ("threads", lambda: _step_threads(store, people, grace, did)),
            ("apps", lambda: _step_apps(store, people)),
            ("logins", lambda: _step_logins(people)),
            ("files", lambda: _step_files(people)),
            ("rows", lambda: _step_rows(store, people, second=second)),
        ):
            try:
                for k, v in (step() or {}).items():
                    counts[k] = counts.get(k, 0) + v
            except Exception:  # noqa: BLE001 - do the rest, then try again
                ok = False
                log.exception("account deletion %s: step %s", did, name)
        ok = ok and not people.get("folders")    # some would not go yet
        cj = json.dumps(counts)
        if second and ok:
            _finish(store, {**d, "counts": counts})
        elif ok:
            deleted_accounts.update(store, did, state="settling", counts_json=cj,
                                    swept_at=deleted_accounts.now())
        else:
            deleted_accounts.update(store, did, counts_json=cj,
                                    swept_at=deleted_accounts.now())
        return ok


def _claim_second(store: Any, did: str, emails: list[str]) -> bool:
    """Start the second pass, unless they were invited back. One transaction:
    an invitation lands before it (no pass) or waits until it is over."""
    def go(c):
        for e in emails:
            if not deleted_accounts.is_tombstoned(c, e) or c.execute(
                    "SELECT 1 FROM users WHERE email = ?", (e,)).fetchone():
                return False
        c.execute("UPDATE account_deletions SET state = 'sweeping' WHERE id = ?", (did,))
        return True
    return _tx(store, go)


def _finish(store: Any, d: dict) -> None:
    emails = d["people"]["emails"]

    def go(c):
        if "app_token_revocations" in _tables(c):
            for e in emails:
                c.execute("DELETE FROM app_token_revocations WHERE lower(email) = ?"
                          " AND revoked_at < ?", (e, time.time() - 12 * 3600))
    _tx(store, go)
    deleted_accounts.update(store, d["id"], state="done", people_json=None,
                            counts_json=json.dumps(d["counts"]),
                            finished_at=deleted_accounts.now())
    log.info("account deletion %s: finished", d["id"])


def start(store: Any, did: str) -> None:
    """Run the clean-up without holding the reply open for it."""
    threading.Thread(target=_quietly, args=(store, did), daemon=True,
                     name="account-deletion").start()


def _quietly(store: Any, did: str) -> None:
    try:
        run(store, did)
    except Exception:  # noqa: BLE001 - the sweep picks it up
        log.exception("account deletion %s", did)


def resume(store: Any) -> int:
    """From the app's sweep loop: finish what a restart or an error left, and
    make the second pass over anything written late."""
    base = getattr(store, "_base", None) or store
    n = 0
    for d in deleted_accounts.open_deletions(base):
        since = deleted_accounts.now() - (d["swept_at"] or 0)
        if d["state"] == "settling" and since < SETTLE_SECS:
            continue
        if d["attempts"] > MAX_ATTEMPTS:   # still failing: slower, and loudly
            if since < 3600:
                continue
            log.error("account deletion %s keeps failing; see the log above", d["id"])
        run(base, d["id"])
        n += 1
    return n
