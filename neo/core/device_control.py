"""Per-device permissions + the remote command queue.

Every paired device (the Neo desktop app on a Mac/PC) carries a CLOSED set of
permissions its OWNER turns on and off from Settings → My devices:

  browser   Neo drives Chrome on this device (the browser bridge).     default ON
  imessage  Neo reads texts and delivers approved ones (Mac only).     default ON
  terminal  Neo runs shell commands here as the signed-in user —       default OFF
            builds, tests, `xcodebuild`, `adb`. Every command is
            recorded with who asked, from which task, and its output.
  admin     Those commands may use `sudo -n` (administrator / root).   default OFF
            Requires terminal. macOS still asks for a password unless
            the machine's sudoers allows it, so this permission can
            only ever ALLOW sudo, never bypass the OS.

The first two default ON because they are what a paired device already did
before this table existed; turning them off is new. The two that reach a
shell default OFF and only the device OWNER may turn them on — not a person
the device is shared with, and not a super admin (a super admin may turn any
permission OFF, e.g. on a departed user's box, never ON).

Commands: ``enqueue`` (owner only, terminal granted) → the desktop app
long-polls ``claim`` (re-checks the grant at delivery: a permission revoked
after queueing stops the command) → it streams ``report`` chunks and a final
exit code. Rows live in state.db next to the device registry.

STATE.DB HYGIENE. This table shares state.db with
tasks and messages, and its churn was part of the app freezing: a bulk
transfer through stdout wrote ~10 MB/min of output, each chunk re-read and
rewrote the whole column, the poll's ``claim`` committed once a second even
with nothing queued, and every ``get`` ran a write+commit reap. So: the
schema is set up once per process per DB; ``claim`` writes only when
something is queued; ``get``/``recent`` reap at most every ``REAP_EVERY_SECS``;
``report`` appends in SQL; and output of finished rows older than a day is
cleared in small batches at most once an hour (``prune_finished``).
"""
from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from typing import Any

PERMISSIONS: dict[str, dict[str, Any]] = {
    "browser": {"default": True, "label": "Browser control",
                "help": "Neo can drive Chrome on this device."},
    "imessage": {"default": True, "label": "Messages",
                 "help": "Neo can read texts and send ones you approve (Mac only)."},
    "terminal": {"default": False, "label": "Terminal",
                 "help": "Neo can run commands here as you (builds, tests). Every run is logged."},
    "admin": {"default": False, "label": "Administrator (sudo)",
              "help": "Commands may use sudo. Needs Terminal on; the OS may still require a password."},
}
OWNER_ONLY_GRANT = frozenset({"terminal", "admin"})
REQUIRES = {"admin": "terminal"}

MAX_TIMEOUT_SECS = 3600
DEFAULT_TIMEOUT_SECS = 600
OUTPUT_CAP = 512 * 1024          # bytes of combined output kept per command
CLIP_MARKER = "\n… [output clipped] …\n"
REAP_EVERY_SECS = 30.0           # get()/recent() reap at most this often per process
PRUNE_EVERY_SECS = 3600.0        # at most one prune pass per hour per process
PRUNE_AGE_SECS = 24 * 3600       # finished rows older than this lose their output
PRUNE_BATCH = 100                # rows per write transaction (keeps the lock short)
PRUNE_MAX_ROWS = 500             # rows examined per pass
PRUNE_STATUSES = ("done", "failed", "expired")
QUEUE_TTL_SECS = 15 * 60         # an undelivered command expires
MAX_CMD_LEN = 8000

# A SECRET ARGUMENT never touches the database (the home VM pane
# types passwords). ``enqueue(..., secret=...)`` stores the command with this
# slot in it and keeps the value in THIS process's memory; ``claim`` fills
# the slot at delivery and forgets it. A restart between the two loses the
# value, and the command fails rather than run with the slot in it.
SECRET_SLOT = "@@NEO_SECRET@@"
_SECRETS: dict[str, str] = {}

# In-process wake-ups. The device long-poll used to re-read the
# queue once a second, which put ~0.5s of dead time in front of every
# command; a live screen made of commands needs it gone. ``enqueue`` and
# ``report`` bump a per-device generation and notify; the poll and a caller
# waiting on its command watch that instead of sleeping. The DB stays the
# truth: a poll still re-reads it at least once a second, so a command
# queued by ANOTHER process is delivered exactly as before.
_WAKE = threading.Condition()
_GEN: dict[str, int] = {}


def _bump(device_id: str) -> None:
    with _WAKE:
        _GEN[device_id] = _GEN.get(device_id, 0) + 1
        _WAKE.notify_all()


def generation(device_id: str) -> int:
    """This process's change counter for ``device_id`` (cheap, no I/O)."""
    return _GEN.get(device_id, 0)


def wait_change(device_id: str, seen: int, timeout: float) -> int:
    """Block until ``generation(device_id) != seen`` or ``timeout``."""
    with _WAKE:
        _WAKE.wait_for(lambda: _GEN.get(device_id, 0) != seen, timeout=timeout)
        return _GEN.get(device_id, 0)


_SCHEMA_READY: set[str] = set()
_SCHEMA_LOCK = threading.Lock()
_LAST_REAP: dict[str, float] = {}
_LAST_PRUNE: dict[str, float] = {}
_PRUNE_WM: dict[str, int] = {}   # rowid the prune has walked past, per DB
_PRUNE_LOCK = threading.Lock()


def _db_key() -> str:
    from neo.core import devices
    return str(devices._state_db())  # noqa: SLF001


def _conn(db_path: str | None = None) -> sqlite3.Connection:
    """The device-command DB. ``db_path`` pins a path resolved earlier: a
    background pass (the prune thread) must work on the DB that was current
    when it was TRIGGERED, never re-read the env later and land on another."""
    from neo.core import devices
    if db_path is None:
        conn = devices._conn()  # noqa: SLF001 — same DB + busy timeout as the registry
        key = _db_key()
    else:
        conn = devices._db_connect(db_path, timeout=15)  # noqa: SLF001
        conn.execute("PRAGMA busy_timeout=15000")
        key = db_path
    if key not in _SCHEMA_READY:
        with _SCHEMA_LOCK:
            if key not in _SCHEMA_READY:
                _ensure_schema(conn)
                _SCHEMA_READY.add(key)
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    """Once per process per DB path, not on every connection."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS device_permissions ("
        " device_id TEXT NOT NULL, permission TEXT NOT NULL,"
        " enabled INTEGER NOT NULL, changed_by TEXT, changed_at INTEGER,"
        " PRIMARY KEY (device_id, permission))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS device_commands ("
        " id TEXT PRIMARY KEY, device_id TEXT NOT NULL, requested_by TEXT NOT NULL,"
        " task_number INTEGER, command TEXT NOT NULL, cwd TEXT, timeout_secs INTEGER,"
        " as_admin INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL,"
        " exit_code INTEGER, output TEXT NOT NULL DEFAULT '', error TEXT,"
        " created_at REAL, delivered_at REAL, finished_at REAL)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS device_commands_q"
                 " ON device_commands (device_id, status)")


# --- permissions --------------------------------------------------------------

def permissions(device_id: str) -> dict[str, bool]:
    """The effective permission map (defaults filled in, dependencies applied)."""
    out = {k: bool(v["default"]) for k, v in PERMISSIONS.items()}
    conn = _conn()
    try:
        for perm, enabled in conn.execute(
                "SELECT permission, enabled FROM device_permissions WHERE device_id = ?",
                (device_id,)):
            if perm in out:
                out[perm] = bool(enabled)
    finally:
        conn.close()
    for perm, needs in REQUIRES.items():
        if not out.get(needs):
            out[perm] = False
    return out


def allowed(device_id: str, permission: str) -> bool:
    return bool(permissions(device_id).get(permission))


class PermissionRefused(Exception):
    pass


def set_permission(device_id: str, permission: str, enabled: bool, *,
                   actor: str, actor_is_owner: bool, actor_is_super: bool) -> dict[str, bool]:
    """Owner flips anything; a super admin may only turn things OFF."""
    if permission not in PERMISSIONS:
        raise PermissionRefused(f"unknown permission {permission!r}; "
                                f"allowed: {', '.join(PERMISSIONS)}")
    if not actor_is_owner:
        if not actor_is_super:
            raise PermissionRefused("owner_only")
        if enabled:
            raise PermissionRefused("only the device owner can turn a permission on")
    if enabled and permission in REQUIRES and not allowed(device_id, REQUIRES[permission]):
        raise PermissionRefused(f"turn on {REQUIRES[permission]} first")
    now = int(time.time())
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO device_permissions VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(device_id, permission) DO UPDATE SET enabled = excluded.enabled,"
            " changed_by = excluded.changed_by, changed_at = excluded.changed_at",
            (device_id, permission, 1 if enabled else 0, actor, now))
        # Turning terminal off takes admin with it, and stops anything queued.
        if not enabled and permission in ("terminal", "admin"):
            if permission == "terminal":
                conn.execute(
                    "INSERT INTO device_permissions VALUES (?, 'admin', 0, ?, ?) "
                    "ON CONFLICT(device_id, permission) DO UPDATE SET enabled = 0,"
                    " changed_by = excluded.changed_by, changed_at = excluded.changed_at",
                    (device_id, actor, now))
            conn.execute(
                "UPDATE device_commands SET status = 'refused', finished_at = ?,"
                " error = 'permission turned off before delivery'"
                " WHERE device_id = ? AND status = 'queued'"
                + ("" if permission == "terminal" else " AND as_admin = 1"),
                (time.time(), device_id))
        conn.commit()
    finally:
        conn.close()
    return permissions(device_id)


def describe() -> list[dict[str, Any]]:
    return [{"key": k, "label": v["label"], "help": v["help"], "default": v["default"],
             "owner_only": k in OWNER_ONLY_GRANT, "requires": REQUIRES.get(k)}
            for k, v in PERMISSIONS.items()]


# --- commands -----------------------------------------------------------------

_COLS = ("id", "device_id", "requested_by", "task_number", "command", "cwd",
         "timeout_secs", "as_admin", "status", "exit_code", "output", "error",
         "created_at", "delivered_at", "finished_at")


def _row(r) -> dict[str, Any]:
    d = dict(zip(_COLS, r))
    d["as_admin"] = bool(d["as_admin"])
    return d


def enqueue(device_id: str, command: str, *, requested_by: str, is_owner: bool,
            cwd: str | None = None, timeout_secs: int | None = None,
            as_admin: bool = False, task_number: int | None = None,
            secret: str | None = None) -> dict[str, Any]:
    command = (command or "").strip()
    if not command:
        raise PermissionRefused("empty command")
    if secret is not None and (SECRET_SLOT not in command or not secret
                               or len(secret) > MAX_CMD_LEN):
        raise PermissionRefused("a secret needs exactly one slot in the command")
    if len(command) > MAX_CMD_LEN:
        raise PermissionRefused("command too long")
    if not is_owner:
        raise PermissionRefused("only the device owner can run commands on it")
    perms = permissions(device_id)
    if not perms.get("terminal"):
        raise PermissionRefused("terminal is off for this device — the owner turns it on "
                                "in Settings → My devices")
    if as_admin and not perms.get("admin"):
        raise PermissionRefused("administrator (sudo) is off for this device")
    t = int(timeout_secs or DEFAULT_TIMEOUT_SECS)
    t = max(5, min(t, MAX_TIMEOUT_SECS))
    cid = "cmd_" + uuid.uuid4().hex[:16]
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO device_commands (id, device_id, requested_by, task_number,"
            " command, cwd, timeout_secs, as_admin, status, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?)",
            (cid, device_id, requested_by, task_number, command, cwd or None, t,
             1 if as_admin else 0, time.time()))
        if secret is not None:
            _SECRETS[cid] = secret
        conn.commit()
    finally:
        conn.close()
    _bump(device_id)
    return get(cid)  # type: ignore[return-value]


def _reap(conn) -> None:
    """A command 'running' well past its own timeout means the device went
    away mid-run (asleep, app quit). Say so instead of 'running' forever.
    Throttled per process (``REAP_EVERY_SECS``) and read-first: no write
    transaction unless a row is actually overdue."""
    key = _db_key()
    now = time.time()
    if now - _LAST_REAP.get(key, 0.0) < REAP_EVERY_SECS:
        return
    _LAST_REAP[key] = now
    if conn.execute("SELECT 1 FROM device_commands WHERE status = 'running'"
                    " AND delivered_at < ? - timeout_secs - 120 LIMIT 1",
                    (now,)).fetchone() is None:
        return
    conn.execute("UPDATE device_commands SET status = 'failed', finished_at = ?,"
                 " error = 'device stopped reporting' WHERE status = 'running'"
                 " AND delivered_at < ? - timeout_secs - 120", (now, now))
    conn.commit()


def get(cid: str) -> dict[str, Any] | None:
    conn = _conn()
    try:
        _reap(conn)
        r = conn.execute(f"SELECT {', '.join(_COLS)} FROM device_commands WHERE id = ?",
                         (cid,)).fetchone()
    finally:
        conn.close()
    return _row(r) if r else None


def recent(device_id: str, limit: int = 20) -> list[dict[str, Any]]:
    conn = _conn()
    try:
        _reap(conn)
        rows = conn.execute(
            f"SELECT {', '.join(_COLS)} FROM device_commands WHERE device_id = ?"
            " ORDER BY created_at DESC LIMIT ?", (device_id, int(limit))).fetchall()
    finally:
        conn.close()
    return [_row(r) for r in rows]


def claim(device_id: str) -> list[dict[str, Any]]:
    """Hand queued commands to the polling device, exactly once. The grant is
    re-read HERE: a command queued before the owner turned terminal off never
    runs, and an expired one is marked so rather than delivered late."""
    now = time.time()
    _maybe_prune()
    conn = _conn()
    try:
        # The device polls this about once a second: with nothing queued it
        # must be a read, never a write + commit.
        if conn.execute("SELECT 1 FROM device_commands"
                        " WHERE device_id = ? AND status = 'queued' LIMIT 1",
                        (device_id,)).fetchone() is None:
            return []
    finally:
        conn.close()
    perms = permissions(device_id)
    conn = _conn()
    try:
        conn.execute("UPDATE device_commands SET status = 'expired', finished_at = ?"
                     " WHERE device_id = ? AND status = 'queued' AND created_at < ?",
                     (now, device_id, now - QUEUE_TTL_SECS))
        rows = [_row(r) for r in conn.execute(
            f"SELECT {', '.join(_COLS)} FROM device_commands"
            " WHERE device_id = ? AND status = 'queued' ORDER BY created_at",
            (device_id,)).fetchall()]
        out = []
        for c in rows:
            if not perms.get("terminal") or (c["as_admin"] and not perms.get("admin")):
                conn.execute("UPDATE device_commands SET status = 'refused', finished_at = ?,"
                             " error = 'permission off at delivery' WHERE id = ?", (now, c["id"]))
                _SECRETS.pop(c["id"], None)
                continue
            command = c["command"]
            if SECRET_SLOT in command:
                secret = _SECRETS.pop(c["id"], None)
                if secret is None:
                    conn.execute("UPDATE device_commands SET status = 'failed', finished_at = ?,"
                                 " error = 'its secret argument was lost (server restarted"
                                 " before delivery); send it again' WHERE id = ?",
                                 (now, c["id"]))
                    continue
                command = command.replace(SECRET_SLOT, secret, 1)
            n = conn.execute("UPDATE device_commands SET status = 'running', delivered_at = ?"
                             " WHERE id = ? AND status = 'queued'", (now, c["id"])).rowcount
            if n:
                out.append({"id": c["id"], "command": command, "cwd": c["cwd"],
                            "timeout_secs": c["timeout_secs"], "as_admin": c["as_admin"]})
        conn.commit()
    finally:
        conn.close()
    return out


def report(device_id: str, cid: str, *, chunk: str = "", done: bool = False,
           exit_code: int | None = None, error: str | None = None) -> bool:
    """Append output from the device; finish the command when ``done``. A
    device can only report on ITS OWN commands.

    The append happens IN SQL: the old read-concat-rewrite pulled
    up to 512 KB into Python per chunk. Over ``OUTPUT_CAP`` bytes it keeps the
    head (what started) and the tail (how it ended), exactly as before."""
    half = OUTPUT_CAP // 2
    cur = "(coalesce(output, '') || :chunk)"
    new_output = (f"CASE WHEN length(CAST({cur} AS BLOB)) > :cap"
                  f" THEN substr({cur}, 1, :half) || :marker || substr({cur}, -:half)"
                  f" ELSE {cur} END")
    params: dict[str, Any] = {"chunk": chunk or "", "cap": OUTPUT_CAP, "half": half,
                              "marker": CLIP_MARKER, "id": cid, "device": device_id}
    sets = f"output = {new_output}"
    if done:
        sets += (", status = :status, exit_code = :exit_code, error = :error,"
                 " finished_at = :finished_at")
        params.update(status="done" if exit_code == 0 else "failed", exit_code=exit_code,
                      error=(error or None), finished_at=time.time())
    conn = _conn()
    try:
        n = conn.execute(f"UPDATE device_commands SET {sets}"
                         " WHERE id = :id AND device_id = :device AND status = 'running'",
                         params).rowcount
        conn.commit()
    finally:
        conn.close()
    if not n:
        return False
    _bump(device_id)
    if done:
        _maybe_prune()
    return True


def prune_finished(*, now: float | None = None, older_than: float = PRUNE_AGE_SECS,
                   batch: int = PRUNE_BATCH, max_rows: int = PRUNE_MAX_ROWS,
                   pause: float = 0.2, db_path: str | None = None) -> int:
    """Clear ``output`` on done/failed/expired rows created more than
    ``older_than`` ago. The row itself (who ran what, when, exit code) stays
    as the audit record; only the bulk goes.

    Walks rowid order from a per-process watermark and stops at the first row
    younger than the cutoff (rowids grow with time), so a pass never scans the
    whole table and a row is examined once per process. Each batch is its own
    short write transaction. Returns how many rows were cleared."""
    now = time.time() if now is None else now
    cutoff = now - older_than
    key = db_path or _db_key()
    cleared = scanned = 0
    while scanned < max_rows:
        wm = _PRUNE_WM.get(key, 0)
        conn = _conn(db_path)
        try:
            rows = conn.execute(
                "SELECT rowid, status, created_at FROM device_commands"
                " WHERE rowid > ? ORDER BY rowid LIMIT ?",
                (wm, max(1, min(batch, max_rows - scanned)))).fetchall()
            stop = len(rows) < batch
            ids: list[int] = []
            for rid, status, created in rows:
                if created is not None and created >= cutoff:
                    stop = True
                    break
                wm = rid
                if status in PRUNE_STATUSES:
                    ids.append(rid)
            if ids:
                cleared += conn.execute(
                    "UPDATE device_commands SET output = '' WHERE output != ''"
                    f" AND rowid IN ({', '.join('?' * len(ids))})", ids).rowcount
                conn.commit()
        finally:
            conn.close()
        _PRUNE_WM[key] = wm
        scanned += len(rows)
        if stop or not rows:
            break
        if pause:
            time.sleep(pause)
    return cleared


def _maybe_prune() -> None:
    """At most one ``prune_finished`` pass per hour per process, on a daemon
    thread so it never delays a device poll or report."""
    try:
        key = _db_key()
    except Exception:  # noqa: BLE001 — hygiene must never fail a poll
        return
    now = time.time()
    with _PRUNE_LOCK:
        if now - _LAST_PRUNE.get(key, 0.0) < PRUNE_EVERY_SECS:
            return
        _LAST_PRUNE[key] = now

    def _run() -> None:
        try:
            prune_finished(db_path=key)
        except Exception:  # noqa: BLE001 — opportunistic; next hour tries again
            pass

    threading.Thread(target=_run, name="device-commands-prune", daemon=True).start()


def discard(cid: str) -> None:
    """Drop one finished command's row: the home VM pane's screen frames
    (read-only grabs, 50-200 KB each, several a second) would otherwise put
    gigabytes an hour into state.db and bury the device's real command
    history. Never used for a command that changed anything."""
    _SECRETS.pop(cid, None)
    conn = _conn()
    try:
        conn.execute("DELETE FROM device_commands WHERE id = ? AND status NOT IN"
                     " ('queued', 'running')", (cid,))
        conn.commit()
    finally:
        conn.close()
