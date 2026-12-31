"""What an app leaves behind when it is deleted, and how each piece is closed.

A slug can be registered again by anyone, so everything stored under it must
go with the app: otherwise the next owner gets the last owner's script, run
results, customer credentials or grants. ``org_apps.remove_app`` calls this,
and ``add_app`` calls ``purge`` for a brand-new record, which also covers apps
deleted before deletion took everything.

Kept on purpose: ``org_app_seeds`` (so a shipped app an admin deleted stays
deleted), write CEILINGS (a limit, not a grant), and the audit log, whose
rows are renamed so that no app can read them.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shlex
import shutil
import sqlite3
import threading
import time
from pathlib import Path

log = logging.getLogger("neo.app_leftovers")

# Rows that only a live app of that name can have written.
_TABLES = ("app_unapproved", "app_standing_runs", "app_automations", "app_automation_versions", "app_runs",
           "app_releases", "app_release_content", "app_release_blobs",
           "app_service_content", "app_store_installs", "app_store_forks",
           "app_installs", "app_ui_files", "app_ui_versions", "app_ui_data",
           "app_git_objects", "app_git_refs", "app_read_grants")


def _has(conn: sqlite3.Connection, table: str) -> bool:
    """These tables are created on first use, so they may not exist yet."""
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                        " AND name = ?", (table,)).fetchone() is not None


def is_shipped(slug: str) -> bool:
    """Is this a slug Neo itself ships? Unreadable counts as yes: callers use
    it to decide that deleting is safe."""
    try:
        from neo.core.integrations_registry import REGISTRY  # noqa: WPS433
        from neo.domain import app_seed  # noqa: WPS433
        return slug in app_seed.seeds() or any(i.slug == slug for i in REGISTRY)
    except Exception:  # noqa: BLE001
        log.warning("app_leftovers: cannot tell if %s is shipped", slug, exc_info=True)
        return True


def purge(conn: sqlite3.Connection, slug: str) -> bool:
    """Delete the rows stored under ``slug``. The caller commits.

    Does nothing and returns False while an app of that name EXISTS, archived
    or not, whatever the caller believed. The caller holds the write lock, so
    no other process can register the name between this check and the deletes."""
    if conn.execute("SELECT 1 FROM org_apps WHERE slug = ?", (slug,)).fetchone():
        return False
    for table in _TABLES:
        if _has(conn, table):
            conn.execute(f"DELETE FROM {table} WHERE slug = ?", (slug,))
    if _has(conn, "app_action_log"):
        # An audit log is kept, under a name no app can have ('#').
        conn.execute("UPDATE app_action_log SET slug = ? WHERE slug = ?",
                     (f"{slug}#deleted-{int(time.time())}", slug))
    return True


def close_connection(conn: sqlite3.Connection, slug: str) -> None:
    """End what people granted to the connection ``slug``. Caller commits.

    Only on deletion, never at registration: an admin may set these first."""
    from neo.core.integrations_registry import REGISTRY  # noqa: WPS433
    if any(i.slug == slug for i in REGISTRY):
        return      # Neo's own connection of that name lives on
    for table in ("connection_sharing", "connection_runtime"):
        if _has(conn, table):
            conn.execute(f"DELETE FROM {table} WHERE slug = ?", (slug,))
    if _has(conn, "connection_grants"):
        conn.execute("DELETE FROM connection_grants WHERE provider = ?", (slug,))
    if _has(conn, "connection_borrow_requests"):
        conn.execute("DELETE FROM connection_borrow_requests"
                     " WHERE slug = ? AND status = 'pending'", (slug,))
    scoped = _has(conn, "app_action_scopes") and conn.execute(
        "SELECT 1 FROM app_action_scopes WHERE connection = ?", (slug,)).fetchone()
    ceiling = _has(conn, "app_action_ceilings") and conn.execute(
        "SELECT 1 FROM app_action_ceilings WHERE kind = 'connection' AND key = ?",
        (slug,)).fetchone()
    if scoped or ceiling:
        # Emptied, not deleted: without a row, a connection with a ceiling may
        # write up to that ceiling. Empty allows nothing until a super admin
        # sets a scope again.
        from neo.domain import app_actions  # noqa: WPS433
        conn.execute(app_actions.SCOPES_DDL)
        conn.execute("INSERT OR REPLACE INTO app_action_scopes VALUES (?,?,?,?,?)",
                     (slug, json.dumps(app_actions._NOTHING), "system",
                      int(time.time()), "emptied: the app was deleted"))


def delete_source_folder(slug: str) -> None:
    """The working copy of the app's source; its history is in the tables."""
    from neo.domain import app_git  # noqa: WPS433
    shutil.rmtree(app_git.repo_path(slug), ignore_errors=True)


def delete_install_files(slug: str, *, client: bool = True) -> None:
    """Delete the customers' tokens and, with ``client``, the app's own OAuth
    client (an operator may place that before the app is registered). A key
    file that an install merely names is shared, and stays."""
    from neo.domain import app_installs  # noqa: WPS433
    if client:
        app_installs.client_path(slug).unlink(missing_ok=True)
    mine = re.compile(rf"app_install__{re.escape(slug)}__[a-f0-9]{{16}}\.json")
    gone = []
    try:
        for p in app_installs.creds_dir().glob(f"app_install__{slug}__*.json"):
            if mine.fullmatch(p.name):
                token = app_installs.google_token(p)
                p.unlink(missing_ok=True)
                gone += [token] if token else []
    finally:
        # Deleted here, a token still works for whoever has a copy. Google is told
        # on a thread of its own: the caller holds the database.
        if gone:
            threading.Thread(target=app_installs.revoke_all, args=(slug, gone),
                             name=f"revoke-{slug}").start()


# --- service apps ------------------------------------------------------------


# Whose data the folder of a service app holds. ``registration`` is the record it
# belongs to while that app exists, however often the app changes owner; empty
# once the app is deleted, and then ``owner`` is the person it belongs to.
_CLAIM_DDL = ("CREATE TABLE IF NOT EXISTS app_service_data ("
              " slug TEXT PRIMARY KEY, registration TEXT NOT NULL,"
              " owner TEXT NOT NULL, noted_at INTEGER NOT NULL)")
# The same for the release before claims, which Neo can go back to: kept right for
# it, and proof of nothing here.
_NOTE_DDL = ("CREATE TABLE IF NOT EXISTS app_service_state_left ("
             " slug TEXT PRIMARY KEY, owner TEXT NOT NULL,"
             " removed_at INTEGER NOT NULL)")
# That release knows no claims. An app that gets a port
# without a claim of its own was installed by such a release, so what the claim
# says is out of date. The database drops it then, whichever release runs.
_PORT = "CASE WHEN json_valid({0}.spec_json) THEN json_extract({0}.spec_json, '$.port') END"
_CLAIM_TRIGGER = (
    "CREATE TRIGGER IF NOT EXISTS app_service_data_outdated_2"
    " AFTER UPDATE OF spec_json ON org_apps"
    f" WHEN {_PORT.format('NEW')} IS NOT NULL AND {_PORT.format('OLD')} IS NULL"
    " BEGIN DELETE FROM app_service_data WHERE slug = NEW.slug AND registration IS NOT"
    " (COALESCE(NEW.created_by, '') || '|' || COALESCE(CAST(NEW.created_at AS INTEGER), 0)); END")


def retire_service(slug: str, spec: dict) -> bool:
    """Stop the service of an app that is being deleted. False: it has none.

    Raises ``app_service.ServiceStillRunning``, having changed nothing, when it
    will not stop. Once the record is gone nobody could see that it still runs
    and serves its data, and its port would go to another app."""
    from neo.domain import app_service  # noqa: WPS433
    if not app_service.has_service(slug, spec):
        return False
    app_service.take_down(slug, spec)
    return True


def _data_folders(slug: str) -> tuple[Path, Path]:
    """The app's two paths: systemd keeps the data in ``private/``, which only
    root can open, and puts a link to it at the other path."""
    from neo.domain import app_service, org_apps  # noqa: WPS433
    org_apps.service_unit_name(slug)        # validates the slug, or raises
    link = app_service.state_dir(slug)
    if not link.is_absolute():
        raise ValueError("APP_STATE_ROOT must be a full path")
    return link, link.parent / "private" / link.name


def _gone(path: Path) -> bool:
    """Only when the system says so. Not being allowed to look, which is the
    normal case for Neo's own account and ``private/``, is not "gone"."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _wrote_its_unit(conn: sqlite3.Connection, slug: str, unit: Path | None = None) -> bool:
    """For apps installed by a release that kept no claims: only an app's own
    install writes its unit file, so one newer than the registration is its.

    Except that such a release's restart can write the file of an app that was
    deleted meanwhile. Then its note names neither person of the app of now."""
    from neo.domain import app_service, org_apps  # noqa: WPS433
    created_by, created, owner = conn.execute(
        "SELECT lower(trim(COALESCE(created_by, ''))), COALESCE(CAST(created_at AS INTEGER), 0),"
        " lower(trim(COALESCE(owner_email, ''))) FROM org_apps WHERE slug = ?",
        (slug,)).fetchone()
    if _has(conn, "app_service_state_left") and conn.execute(
            "SELECT 1 FROM app_service_state_left WHERE slug = ? AND removed_at <= ?"
            " AND owner NOT IN (?, ?)", (slug, created, created_by, owner)).fetchone():
        return False
    try:
        if unit is None:
            written = os.lstat(app_service.UNIT_DIR / org_apps.service_unit_name(slug))
        else:
            with _as_root():                    # the move: only root can see it
                if _absent(unit):
                    return False
                written = os.lstat(unit)
    except (OSError, ValueError):
        if unit is not None:
            raise                               # it cannot be told, so the move stops
        return False
    return bool(created) and written.st_mtime >= created


def _look(conn: sqlite3.Connection, slug: str) -> tuple[str, str, sqlite3.Row | None, bool]:
    """(this registration, its owner, the claim, is the data this app's)."""
    rec = conn.execute("SELECT created_by, CAST(created_at AS INTEGER) AS created_at, owner_email FROM org_apps"
                       " WHERE slug = ?", (slug,)).fetchone()
    if rec is None:
        raise ValueError(f"no app '{slug}'")
    if "\ufffd" in f"{rec['created_by']}{rec['owner_email']}":
        # What damaged text is read as. Two damaged names would look the same.
        raise ValueError(f"cannot tell whose app '{slug}' is: its record is damaged")
    created = int(rec["created_at"] or 0)
    me = f"{rec['created_by'] or ''}|{created}"
    owner = (rec["owner_email"] or rec["created_by"] or "").strip().lower()
    claim = conn.execute("SELECT registration, owner FROM app_service_data WHERE slug = ?",
                         (slug,)).fetchone() if _has(conn, "app_service_data") else None
    if claim is None:
        return me, owner, None, _wrote_its_unit(conn, slug)
    return me, owner, claim, claim["registration"] == me


def _no_time(conn: sqlite3.Connection, slug: str) -> bool:
    """Whether the app's registration time is damaged: it then proves nothing."""
    return bool(conn.execute(
        "SELECT typeof(created_at) IN ('text', 'blob') OR created_at IN (9e999, -9e999)"
        " FROM org_apps WHERE slug = ?", (slug,)).fetchone()[0])


def _claim(conn: sqlite3.Connection, slug: str, registration: str, owner: str) -> None:
    conn.execute(_CLAIM_DDL)
    # The first one took a damaged registration time for another registration.
    conn.execute("DROP TRIGGER IF EXISTS app_service_data_outdated")
    conn.execute(_CLAIM_TRIGGER)
    conn.execute("INSERT OR REPLACE INTO app_service_data VALUES (?,?,?,?)",
                 (slug, registration, owner, int(time.time())))
    conn.execute(_NOTE_DDL)
    if registration:
        conn.execute("DELETE FROM app_service_state_left WHERE slug = ?", (slug,))
    else:
        conn.execute("INSERT OR REPLACE INTO app_service_state_left VALUES (?,?,?)",
                     (slug, owner, int(time.time())))


def leave_data(conn: sqlite3.Connection, slug: str) -> None:
    """The app is being deleted, its data stays: root owns it. Note whose it
    is, if it is this app's. If not, nothing is noted: being refused over data
    must never make anyone its owner. Before the record goes; caller commits."""
    try:
        _me, owner, _claimed, mine = _look(conn, slug)
    except ValueError:
        return
    if mine:
        _claim(conn, slug, "", owner)


@contextlib.contextmanager
def _as_root():
    """The move from an older account is started by root and acts as Neo. Root again
    for the block, which may only look at or rename what is root's: never the
    database or anything else in a folder of Neo's. Does nothing in any other process."""
    me = os.geteuid()
    if os.getuid() or not me:
        yield
        return
    os.seteuid(0)
    try:
        yield
    finally:
        os.seteuid(me)


def _absent(path: Path) -> bool:
    """For the move: raises when that cannot be seen, so that the move stops."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    return False


def _set_aside(*paths: Path) -> None:
    with _as_root():
        for p in paths:
            if not _absent(p):
                os.rename(p, f"{p}.set-aside-{time.time_ns()}")


def set_aside_an_earlier_move(left: Path) -> None:
    """For the cutover from an older account, first of all. An earlier cutover
    that was rolled back left its apps here. The older account's database, which
    counts again, knows nothing of them, so they prove nothing about its apps.
    ``left``: where the script put a copy of their unit files. As root."""
    from neo.domain import app_service  # noqa: WPS433
    with _as_root():        # listdir, because glob finds nothing where it may not look
        names = [] if _absent(left) else sorted(os.listdir(left))
    for unit in (left / n for n in names if re.fullmatch(r"neo-app-.*\.service", n)):
        _set_aside(app_service.UNIT_DIR / unit.name)
        try:
            _set_aside(*_data_folders(unit.stem.removeprefix("neo-app-")))
        except ValueError:
            pass                                # the unit of an app's helper


def claim_moved_data(slug: str, old_unit: Path, own_unit: Path) -> bool:
    """For the same cutover, before it copies the data. False: do not copy what
    is under the app's old name, it is not this app's.

    The app's unit file on the older account tells whose the data is, under the
    old name (``old_unit``) or already under this one (``own_unit``)."""
    from neo.domain import org_apps  # noqa: WPS433
    conn = org_apps._conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        me, owner, claimed, mine = _look(conn, slug)
        if _no_time(conn, slug):
            raise ValueError("its registration time is no number")   # nothing to compare with
        proven = _wrote_its_unit(conn, slug, old_unit)
        if mine and claimed:
            return proven
        if claimed:
            # Someone else's claim. It holds nothing when nothing is there, and
            # then goes to this app, as on install, or the copy would be theirs.
            with _as_root():
                there = not all(_absent(p) for p in _data_folders(slug))
            if there:
                return False
        elif not _wrote_its_unit(conn, slug, own_unit):
            if not proven:
                return True                     # copied, and install will refuse
            _set_aside(*_data_folders(slug))    # an earlier move's copy
        _claim(conn, slug, me, owner)
        conn.commit()
        return proven
    finally:
        conn.close()


def own_data(slug: str, registration: str | None = None) -> str:
    """Before a service is started: raise unless the data is this app's.
    Returns which registration it is, to pass on. With one given, also raise when
    the name has been registered anew since."""
    from neo.domain import org_apps  # noqa: WPS433
    conn = org_apps._conn()
    try:
        now = org_apps._stamp_mark(slug, conn)  # noqa: SLF001
        _me, _owner, _claimed, mine = _look(conn, slug)
    finally:
        conn.close()
    if registration not in (None, now):
        raise ValueError(f"'{slug}' was deleted and registered again meanwhile")
    if not mine:
        raise ValueError(f"'{slug}' is not installed on this server. Install it first")
    return now


def claim_data(slug: str) -> str:
    """Before a service is installed: make the name's data folder this app's, or
    raise having changed nothing. Returns the registration, for ``own_data``.

    Allowed when it is this app's already, when it was left by the same person,
    or when it is certain that nothing is there. A port, a link, an old unit
    file or an old note is no proof of anything."""
    from neo.domain import app_service, org_apps  # noqa: WPS433
    folders = _data_folders(slug)
    conn = org_apps._conn()
    try:
        seen = None
        while True:
            conn.execute("BEGIN IMMEDIATE")
            me, owner, claimed, mine = _look(conn, slug)
            if _no_time(conn, slug) and not (mine and claimed and not _gone(folders[0])):
                # The move left its data under the old name: it must not start without.
                raise ValueError(f"'{slug}' was not installed: its registration time is no "
                                 "number, so Neo cannot tell which data is its own")
            left_by = claimed["owner"] if claimed and not claimed["registration"] else ""
            now = (me, tuple(claimed) if claimed else None)
            if mine or (left_by and left_by == owner) or now == seen:
                _claim(conn, slug, me, owner)
                stamp = org_apps._stamp_mark(slug, conn)  # noqa: SLF001
                conn.commit()
                return stamp
            conn.rollback()
            if seen:
                raise ValueError(f"'{slug}' was changed meanwhile. Try again")
            # Looking can take a while, so not under the write lock.
            hidden = [p for p in folders if not _gone(p)]
            there = [p for p in hidden if os.path.lexists(p)]
            if there or (hidden and not app_service.systemd_sees_nothing_at(hidden)):
                break
            seen = now
    finally:
        conn.close()
    if not there and not claimed and os.geteuid():
        raise ValueError(
            f"Neo's own account cannot see whether a deleted app named '{slug}' left data "
            "on this server, so nothing was installed. Have the server's administrator "
            "install this app as root, which can look, with the signed release's own "
            "code (`vendor` in Neo's install folder, never `current`)")
    raise ValueError(
        f"a deleted app named '{slug}' left its data on this server, or Neo cannot "
        "see that it is gone. Use another name, or have the server's administrator "
        "delete it and then install this app as root with the signed release's own "
        "code (`vendor` in Neo's install folder, never `current`), because Neo's own "
        "account cannot look there. If this app ran here before, the data can be its own: "
        "copy it first. To delete it: sudo rm -rf "
        + " ".join(shlex.quote(str(p)) for p in folders))
