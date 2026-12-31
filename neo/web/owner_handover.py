"""The main owner hands this Neo over to somebody else.

One person is the main owner: old records without an owner are theirs, and
their own sign-ins lie in the shared credentials folder, where everybody
else's lie in a folder of their own. Changing the name alone would give the
next owner the first one's mailbox, so the sign-ins change place as well:

  1. what counts as the old owner's by default gets their name on it, and
     their sign-ins move to a folder of their own;
  2. the name changes, in one transaction;
  3. a little later, when no process remembers the old name, the new
     owner's sign-ins move to the shared folder.

A marker in org_kv says how far this got. ``resume`` (the app's sweep loop)
finishes it after a restart, or puts everything back if the name had not
changed yet.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from neo.core import connections, integrations_registry, org_config, vault
from neo.core.legacy_names import (
    LEGACY_ENV_PRIMARY_DM, LEGACY_ENV_PRIMARY_USER_ID, env_first,
)

log = logging.getLogger("neo.owner_handover")

CONFIRM_WORD = "HAND OVER"
MARKER = "_owner_handover"
SUPER_ROLES = ("super_admin", "owner")
# Longer than any process remembers an org setting.
SETTLE_SECS = org_config._CACHE_TTL + 5
# Settings that say who the main owner is somewhere else. In the server's
# environment they win over anything saved here, so then it cannot be done
# from the app: alerts about the new owner's mail would go to the old one.
_PINS = ("NEO_DM_CHANNEL", *LEGACY_ENV_PRIMARY_DM,
         "NEO_OWNER_USER_IDS", "ECHO_OWNER_USER_IDS",
         "NEO_SLACK_PRIMARY_USER_ID", *LEGACY_ENV_PRIMARY_USER_ID,
         "NEO_OWNER_PHONE", "ECHO_OWNER_PHONE")

_busy = threading.Lock()


class Refused(Exception):
    pass


def _tx(store: Any, fn):
    from neo.web.account_deletion import _tx as tx
    return tx(store, fn)


def _kv(c: sqlite3.Connection, key: str) -> Any:
    try:
        row = c.execute("SELECT value FROM org_kv WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None
    except (sqlite3.OperationalError, ValueError):
        return None


def under_way(c: sqlite3.Connection) -> bool:
    return bool(_kv(c, MARKER))


def named_main(c: sqlite3.Connection) -> str:
    """The saved name; "" when the environment decides instead."""
    if org_config.primary_user_is_pinned():
        return ""
    return str(_kv(c, "primary_user_email") or "").strip().lower()


def _is_main(c: sqlite3.Connection, email: str) -> bool:
    """Read inside the caller's transaction, never from memory."""
    named = named_main(c)
    if named:
        return named == email
    row = c.execute("SELECT is_primary FROM users WHERE email = ?", (email,)).fetchone()
    return bool(row and row[0])


def _fixed_by_server() -> bool:
    return org_config.primary_user_is_pinned() or bool(env_first(_PINS))


def _can_take(c: sqlite3.Connection, email: str) -> bool:
    row = c.execute("SELECT role, last_seen_at FROM users WHERE email = ?", (email,)).fetchone()
    return bool(row) and (row[0] or "").strip().lower() in SUPER_ROLES and row[1] is not None


def _working(c: sqlite3.Connection, old: str) -> bool:
    """Is Neo working in one of their threads? It holds their sign-ins in
    memory and could write a renewed one to where the next owner's belong."""
    return bool(c.execute("SELECT 1 FROM tasks WHERE status = 'running' AND "
                          "(owner_email = ? OR owner_email IS NULL) LIMIT 1", (old,)).fetchone())


def options(store: Any, email: str) -> dict:
    """What the main owner can choose from. Reads only."""
    from neo.web.account_deletion import _db
    if _fixed_by_server():
        return {"possible": False, "why": "server_fixed", "people": [],
                "confirm_word": CONFIRM_WORD}
    c = _db(store)
    try:
        people = [{"email": r["email"], "name": (r["name"] or "").strip()}
                  for r in c.execute("SELECT email, name FROM users ORDER BY email")
                  if r["email"] != email and _can_take(c, r["email"])]
    finally:
        c.close()
    return {"possible": bool(people), "why": None if people else "nobody",
            "people": people, "confirm_word": CONFIRM_WORD}


# --- the sign-in files -----------------------------------------------------

def _own_files() -> list[str]:
    """Names of files in the shared folder that are the main owner's own."""
    mine, shared = set(), set()
    for i in integrations_registry.all_integrations():
        names = {n for n in (i.token_file, i.flag_file) if n}
        if i.kind == "browser_session":
            names.add(f"{i.slug}_browser_cookies.json")
        if i.per_user_only:
            continue        # never in the shared folder
        (mine if integrations_registry.is_persons_own(i) else shared).update(names)
    return sorted(n for n in mine - shared if n == Path(n).name and not n.startswith("."))


def _here(p: Path) -> bool:
    return p.is_file() and not p.is_symlink()


def _folder(email: str) -> Path:
    d = connections.user_creds_dir(email)
    if d.parent != connections._users_dir() or d.name != email or d.is_symlink():
        raise RuntimeError("no folder of their own for this address")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _aside(p: Path, owner: str) -> None:
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    integrations_registry.set_aside(p, f"{p.name}.disconnected.{stamp}", owner)


def _move_out(old: str, files: list[str]) -> None:
    """Shared folder -> the old owner's."""
    base, own = connections._base(), _folder(old)
    for name in files:
        if _here(base / name):
            if _here(own / name):
                _aside(own / name, old)
            os.replace(base / name, own / name)
    # A computer paired before computers had owners counts as the main
    # owner's. It must not become the next one's.
    bridge = base / "desktop_bridge.json"
    if _here(bridge):
        try:
            data = json.loads(bridge.read_text() or "{}")
        except ValueError:
            data = {}
        if isinstance(data, dict) and data.get("cdp_url") and not data.get("devices"):
            _aside(bridge, old)


def _move_in(who: str, files: list[str]) -> None:
    """That person's own folder -> the shared one."""
    base, own = connections._base(), _folder(who)
    for name in files:
        if _here(own / name) and not (base / name).exists():
            os.replace(own / name, base / name)


def _sort_late(old: str, new: str, files: list[str]) -> None:
    """Sign-ins that appeared in the shared folder since they were moved out:
    renewed by a process that still remembered the old owner, or connected by
    the new one just now. Only what says it is the new owner's stays; what
    does not say whose it is goes to nobody, and is connected again."""
    base, own = connections._base(), _folder(old)
    for i in integrations_registry.all_integrations():
        names = [n for n in (i.token_file, f"{i.slug}_browser_cookies.json") if n in files]
        for name in dict.fromkeys(names):
            p = base / name
            if not _here(p):
                continue
            try:
                who = integrations_registry._identity_for(
                    i, integrations_registry._read_json(p))
            except Exception:  # noqa: BLE001 - unreadable: nobody's
                who = None
            who = str(who or "").strip().lower()
            if who == new:
                continue
            if who == old:
                os.replace(p, own / name)
            else:
                _aside(p, "")


# --- the hand-over ---------------------------------------------------------

def _claim_rows(c: sqlite3.Connection, old: str) -> None:
    from neo.web.account_deletion import _tables
    have = _tables(c)
    for table in ("tasks", "threads", "triage_items"):
        if "owner_email" in have.get(table, ()):
            c.execute(f"UPDATE {table} SET owner_email = ? WHERE owner_email IS NULL",  # noqa: S608
                      (old,))


def _slack_ids(email: str) -> list[str]:
    rec = connections._load_identity().get(email)
    return [str(u) for u in (rec or {}).get("slack_uids") or []] if isinstance(rec, dict) else []


def _switch(c: sqlite3.Connection, old: str, new: str) -> None:
    def put(key, value):
        org_config._put(c, key, value, old)
    _claim_rows(c, old)          # anything written since the first time
    put("primary_user_email", new)
    c.execute("UPDATE users SET is_primary = 0 WHERE email != ? AND is_primary = 1", (new,))
    c.execute("UPDATE users SET is_primary = 1 WHERE email = ?", (new,))
    # Where Neo writes to, or calls, the main owner. The next one sets theirs.
    for key in ("slack_primary_dm_channel", "owner_phone_number", "voice_sidetalk_names"):
        if _kv(c, key):
            put(key, "")
    ids = [u.strip() for u in str(_kv(c, "slack_owner_user_ids") or "").split(",") if u.strip()]
    if ids:                      # the first of these IS the main owner
        gone = {ids[0], *_slack_ids(old)} - set(_slack_ids(new))
        put("slack_owner_user_ids", ",".join(dict.fromkeys(
            [*_slack_ids(new), *(u for u in ids if u not in gone)])))
    if str(_kv(c, "legal_contact_email") or "").strip().lower() == old:
        put("legal_contact_email", "")


def hand_over(store: Any, old: str, new: str) -> None:
    """Make ``new`` the main owner in place of ``old``. Raises ``Refused``
    with nothing changed. The last step follows in ``finish``."""
    old, new = old.strip().lower(), new.strip().lower()
    if _fixed_by_server():
        raise Refused("server_fixed")
    org_config.ensure_table(store)
    files = _own_files()
    with _busy:
        def claim(c):
            if under_way(c):
                raise Refused("under_way")
            if not _is_main(c, old):
                raise Refused("not_main_owner")
            if new == old or not _can_take(c, new):
                raise Refused("cannot_take")
            if _working(c, old):
                raise Refused("still_running")
            org_config._put(c, MARKER, {"from": old, "to": new, "files": files,
                                        "switched": False}, old)
        _tx(store, claim)
        try:
            _prepare(store, old, new, files)
            _commit(store, old, new, files)
        except BaseException:
            _undo(store, old, files)
            raise
    log.info("main owner changed")


def _prepare(store: Any, old: str, new: str, files: list[str]) -> None:
    _folder(new)
    _tx(store, lambda c: _claim_rows(c, old))
    vault.hand_over(old)
    _move_out(old, files)


def _commit(store: Any, old: str, new: str, files: list[str]) -> None:
    def go(c):
        if not under_way(c) or not _is_main(c, old) or not _can_take(c, new):
            raise Refused("cannot_take")     # changed while we were moving
        _switch(c, old, new)
        org_config._put(c, MARKER, {"from": old, "to": new, "files": files,
                                    "switched": True}, old)
    _tx(store, go)
    org_config._clear_cache()


def _undo(store: Any, old: str, files: list[str]) -> None:
    """Before the name changed: put it all back."""
    def still_old(c):
        return not (_kv(c, MARKER) or {}).get("switched")
    if not _tx(store, still_old):
        return                               # it did change; ``finish`` goes on
    _move_in(old, files)
    _tx(store, lambda c: c.execute("DELETE FROM org_kv WHERE key = ?", (MARKER,)))
    org_config._clear_cache()


def finish(store: Any) -> bool:
    """The last step, or the way back. True when there was something to do."""
    from neo.web.account_deletion import _db
    with _busy:
        c = _db(store)
        try:
            m = _kv(c, MARKER)
        finally:
            c.close()
        if not m:
            return False
        old, new, files = m["from"], m["to"], m["files"]
        if not m.get("switched"):
            _undo(store, old, files)
            return True
        _sort_late(old, new, files)
        _move_in(new, files)
        _tx(store, lambda c: c.execute("DELETE FROM org_kv WHERE key = ?", (MARKER,)))
        org_config._clear_cache()
        log.info("main owner hand-over finished")
        return True


def start_finish(store: Any) -> None:
    def later():
        time.sleep(SETTLE_SECS)
        try:
            finish(store)
        except Exception:  # noqa: BLE001 - the sweep loop tries again
            log.exception("main owner hand-over: last step")
    threading.Thread(target=later, daemon=True, name="owner-handover").start()


def resume(store: Any) -> bool:
    """From the sweep loop. Leaves one that has only just switched alone."""
    base = getattr(store, "_base", None) or store
    from neo.web.account_deletion import _db
    c = _db(base)
    try:
        row = c.execute("SELECT updated_at FROM org_kv WHERE key = ?", (MARKER,)).fetchone()
    except sqlite3.OperationalError:
        return False
    finally:
        c.close()
    if not row or time.time() - (row[0] or 0) < SETTLE_SECS + 1:
        return False
    return finish(base)
