"""Which JOB owns which bridge tab — persisted.

Many detached jobs in ONE task can each drive one paired computer's Chrome.
``pane_tabs`` knew tabs per TASK and only in memory, so the jobs closed and
hijacked each other's tabs, and the tabs of a job that was killed, timed out
or looped were never closed: ``BridgeSession.finish()`` is the only closer and those jobs never
reach it. ``keep()``-ed tabs (a captcha left for a person) waited for the 3h dead
hand, which is long enough for the computer to run out of memory.

This is the ledger the fix hangs on. One row per CDP target Neo opened (or a
job leased), in state.db so a restart or a promotion does not forget it:

  owner       ``job:<jti>`` (a detached job's own credential), else
              ``pid:<pid>`` (a raw script in a turn), else ``turn:<task>``.
  opened      1 = Neo opened this tab: it CLOSES when released.
              0 = a lease on a tab that pre-existed (the pane's tab): release
              frees it for another job and never closes it.
  kept_until  set by keep(): a deliberate deliverable. It survives its
              job's end and closes at this time (short TTL, refreshed by a
              human looking at it) instead of after 3h.

Lifecycle: live -> released (owner gone, job ended, relay down, kept TTL
passed, explicit release) -> closed (the sweep closed it, or gave up after
``MAX_CLOSE_ATTEMPTS`` — the device's own orphan reaper is the backstop,
reading ``owned_targets(device)`` off the heartbeat reply).

Rules a caller enforces with :func:`may_drive`: a job drives / closes only a
tab it owns; a tab no live owner holds is leasable; a tab another LIVE job
owns is refused. Turns (the thread itself) are not restricted here.

No tab cap, on purpose (Avery rejected caps): bounded by ownership + reaping.
Pure sqlite + stdlib; the browser work (closing) lives in the web route.
"""
from __future__ import annotations

import contextlib
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

KEEP_TTL_DEFAULT_SECS = 30 * 60      # a kept tab, after the last human view
TURN_OWNER_TTL_SECS = 2 * 3600       # a pid/turn owner with no other liveness
MAX_CLOSE_ATTEMPTS = 3
PRUNE_AFTER_SECS = 24 * 3600

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS tab_owners ("
    " target_id TEXT PRIMARY KEY,"
    " device_id TEXT NOT NULL DEFAULT '',"
    " task_number INTEGER NOT NULL,"
    " requester TEXT NOT NULL,"
    " owner TEXT NOT NULL,"
    " job_name TEXT,"
    " pid INTEGER,"
    " owner_expires_at REAL,"
    " opened INTEGER NOT NULL DEFAULT 1,"
    " url TEXT,"
    " opened_at REAL NOT NULL,"
    " touched_at REAL NOT NULL,"
    " kept_until REAL,"
    " released_at REAL,"
    " release_why TEXT,"
    " closed_at REAL,"
    " close_attempts INTEGER NOT NULL DEFAULT 0)"
)


def keep_ttl_secs() -> float:
    raw = (os.environ.get("NEO_KEPT_TAB_TTL_SECS") or "").strip()
    try:
        return max(float(raw), 60.0) if raw else float(KEEP_TTL_DEFAULT_SECS)
    except ValueError:
        return float(KEEP_TTL_DEFAULT_SECS)


def _db_path() -> Path:
    override = os.environ.get("NEO_TAB_OWNERS_DB")
    if override:
        return Path(override)
    from neo.core import devices
    return devices._state_db()


_SCHEMA_DONE: set[str] = set()


@contextlib.contextmanager
def _conn() -> Iterator[sqlite3.Connection]:
    """One short transaction: commit on success, roll back on error, and
    ALWAYS close (``with sqlite3.connect()`` alone never closes)."""
    path = str(_db_path())
    conn = sqlite3.connect(path, timeout=15)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        if path not in _SCHEMA_DONE:
            conn.execute(_SCHEMA)
            conn.execute("CREATE INDEX IF NOT EXISTS tab_owners_owner ON tab_owners(owner)")
            conn.execute("CREATE INDEX IF NOT EXISTS tab_owners_device ON tab_owners(device_id)")
            _SCHEMA_DONE.add(path)
        with conn:
            yield conn
    finally:
        conn.close()


def _now() -> float:
    return time.time()


def _row(r: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
    return dict(r) if r is not None else None


# ------------------------------------------------------------------ owners

def owner_key(*, job_jti: str | None = None, pid: int | None = None,
              task: int | None = None) -> str:
    """The owner string for a caller: its job credential, else its process,
    else its task."""
    if job_jti:
        return f"job:{job_jti}"
    if pid:
        return f"pid:{int(pid)}"
    return f"turn:{int(task or 0)}"


def _pid_alive(pid: Any) -> bool:
    try:
        p = int(pid)
    except (TypeError, ValueError):
        return False
    if p <= 0:
        return False
    # /proc, never `ps` (CLAUDE.md: the subprocess returned None in the app).
    # A pid owned by another OS user still has a /proc entry.
    return os.path.exists(f"/proc/{p}")


def owner_alive(row: dict[str, Any], now: float | None = None) -> bool:
    """Is the job/process that owns ``row`` still there to drive it?"""
    t = _now() if now is None else now
    exp = row.get("owner_expires_at")
    if exp is not None and float(exp) <= t:
        return False
    owner = str(row.get("owner") or "")
    if owner.startswith("job:"):
        try:
            from neo.core import job_credential as jc
            if jc.is_revoked(owner[4:]):
                return False
        except Exception:  # noqa: BLE001 — can't tell: the expiry still bounds it
            pass
        # A job runs several scripts, so its pid is not its liveness: the job
        # lives until its credential is revoked (exit) or expires (timeout).
        return True
    if owner.startswith("pid:"):
        return _pid_alive(owner[4:])
    return True  # turn:<n> — bounded by owner_expires_at alone


def _is_live(row: dict[str, Any]) -> bool:
    return row.get("released_at") is None


# ---------------------------------------------------------------- mutations

def claim(target_id: str, *, task: int, requester: str, owner: str,
          device_id: str | None = None, job_name: str | None = None,
          pid: int | None = None, owner_expires_at: float | None = None,
          opened: bool = True, url: str = "") -> tuple[bool, dict[str, Any] | str]:
    """Record ``owner`` as the owner of ``target_id``. Idempotent for the
    same owner. Returns ``(True, row)`` or ``(False, reason)``:

    * ``foreign_requester`` — the tab is another person's (never moves);
    * ``owned_by_other`` — another LIVE owner holds it.

    A row whose owner is gone (or that was released) is taken over: a later
    job may resume a kept captcha tab left by one that ended."""
    if not (target_id and requester and owner):
        return False, "bad_claim"
    who = requester.strip().lower()
    now = _now()
    if owner_expires_at is None and not owner.startswith("job:"):
        owner_expires_at = now + TURN_OWNER_TTL_SECS
    with _conn() as c:
        cur = _row(c.execute("SELECT * FROM tab_owners WHERE target_id=?",
                             (target_id,)).fetchone())
        if cur is not None and cur["requester"] != who:
            return False, "foreign_requester"
        if cur is not None and _is_live(cur) and cur["owner"] != owner \
                and owner_alive(cur, now):
            return False, "owned_by_other"
        if cur is not None and _is_live(cur) and cur["owner"] == owner:
            c.execute(
                "UPDATE tab_owners SET device_id=COALESCE(NULLIF(?, ''), device_id),"
                " url=COALESCE(NULLIF(?, ''), url), touched_at=?,"
                " pid=COALESCE(?, pid), opened=MAX(opened, ?) WHERE target_id=?",
                (device_id or "", url or "", now, pid, 1 if opened else 0, target_id))
        else:
            # New, released, or a dead/kept owner's: (re)claimed fresh. A
            # lease on a tab Neo once opened keeps it closeable.
            was_opened = bool(cur and cur.get("opened") and cur.get("closed_at") is None)
            c.execute(
                "INSERT OR REPLACE INTO tab_owners (target_id, device_id,"
                " task_number, requester, owner, job_name, pid, owner_expires_at,"
                " opened, url, opened_at, touched_at, kept_until, released_at,"
                " release_why, closed_at, close_attempts)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,NULL,NULL,0)",
                (target_id, device_id or (cur or {}).get("device_id") or "",
                 int(task), who, owner, job_name, pid, owner_expires_at,
                 1 if (opened or was_opened) else 0, url or (cur or {}).get("url") or "",
                 (cur or {}).get("opened_at") or now, now))
        row = _row(c.execute("SELECT * FROM tab_owners WHERE target_id=?",
                             (target_id,)).fetchone())
    return True, row  # type: ignore[return-value]


def get(target_id: str | None) -> dict[str, Any] | None:
    if not target_id:
        return None
    with _conn() as c:
        return _row(c.execute("SELECT * FROM tab_owners WHERE target_id=?",
                              (str(target_id),)).fetchone())


def may_drive(target_id: str | None, owner: str, requester: str
              ) -> tuple[bool, str | None, dict[str, Any] | None]:
    """``(ok, reason, row)``: may ``owner`` drive or close ``target_id``?

    Yes for its own tab and for a tab no live owner holds (the caller may
    then lease it with ``claim(opened=False)``). No for another person's tab
    and for one a different LIVE owner holds — including a kept tab whose
    job is still running."""
    row = get(target_id)
    if row is None or not _is_live(row):
        return True, None, row
    if row["requester"] != (requester or "").strip().lower():
        return False, "foreign_requester", row
    if row["owner"] == owner:
        return True, None, row
    if owner_alive(row):
        return False, "owned_by_other", row
    return True, None, row


def keep(target_id: str, owner: str, ttl_secs: float | None = None
         ) -> dict[str, Any] | None:
    """Mark the owner's tab as a deliverable: it outlives the job and closes
    ``ttl_secs`` (default 30 min) after the last human view."""
    ttl = keep_ttl_secs() if ttl_secs is None else max(float(ttl_secs), 60.0)
    now = _now()
    with _conn() as c:
        n = c.execute(
            "UPDATE tab_owners SET kept_until=?, touched_at=? WHERE target_id=?"
            " AND owner=? AND released_at IS NULL", (now + ttl, now, target_id, owner)
        ).rowcount
        if not n:
            return None
        return _row(c.execute("SELECT * FROM tab_owners WHERE target_id=?",
                              (target_id,)).fetchone())


def viewed(target_id: str, ttl_secs: float | None = None,
           at: float | None = None) -> bool:
    """A human looked at (or a step used) the tab at ``at`` (default now).
    A KEPT tab's TTL starts over from then; a turn/pid-owned tab's owner
    bound moves out by ``TURN_OWNER_TTL_SECS`` (a tab the human is using in
    the pane is never reaped from under them). A JOB's bound is its
    credential's and is never moved. Never shortens anything."""
    ttl = keep_ttl_secs() if ttl_secs is None else float(ttl_secs)
    now = _now() if at is None else float(at)
    with _conn() as c:
        n = c.execute(
            "UPDATE tab_owners SET kept_until=MAX(kept_until, ?), touched_at=?"
            " WHERE target_id=? AND kept_until IS NOT NULL AND released_at IS NULL",
            (now + ttl, now, target_id)).rowcount
        n += c.execute(
            "UPDATE tab_owners SET owner_expires_at=MAX(COALESCE(owner_expires_at, 0), ?)"
            " WHERE target_id=? AND kept_until IS NULL AND released_at IS NULL"
            " AND owner NOT LIKE 'job:%'",
            (now + TURN_OWNER_TTL_SECS, target_id)).rowcount
        return bool(n)


def release(target_id: str, *, owner: str | None = None, why: str = "released",
            closed: bool = False) -> dict[str, Any] | None:
    """Release one tab. ``owner`` given: only if it is theirs. ``closed``:
    the caller already closed it (nothing left for the sweep to do)."""
    now = _now()
    q = ("UPDATE tab_owners SET released_at=?, release_why=?,"
         " closed_at=CASE WHEN ? THEN ? ELSE closed_at END"
         " WHERE target_id=? AND released_at IS NULL")
    args: list[Any] = [now, why, 1 if closed else 0, now, target_id]
    if owner is not None:
        q += " AND owner=?"
        args.append(owner)
    with _conn() as c:
        if not c.execute(q, args).rowcount:
            return None
        return _row(c.execute("SELECT * FROM tab_owners WHERE target_id=?",
                              (target_id,)).fetchone())


def release_owner(owner: str, why: str = "job_ended") -> list[dict[str, Any]]:
    """The owner is gone (job exit / revoke): release every tab it holds
    EXCEPT kept ones, which run out their own TTL. Returns the released."""
    return _release_where("owner=? AND kept_until IS NULL", (owner,), why)


def release_device(device_id: str, why: str = "relay_down") -> list[dict[str, Any]]:
    """The device's relay dropped: every Playwright connection to it died,
    so no job still drives its tabs. Release the unkept ones; the sweep
    closes them when the device is reachable again, and until then the
    device's own reaper sees them absent from ``owned_targets``."""
    if not device_id:
        return []
    return _release_where("device_id=? AND kept_until IS NULL", (device_id,), why)


def _release_where(where: str, args: Iterable[Any], why: str) -> list[dict[str, Any]]:
    now = _now()
    with _conn() as c:
        rows = [dict(r) for r in c.execute(
            f"SELECT * FROM tab_owners WHERE released_at IS NULL AND {where}",  # noqa: S608
            tuple(args)).fetchall()]
        for r in rows:
            c.execute("UPDATE tab_owners SET released_at=?, release_why=?"
                      " WHERE target_id=?", (now, why, r["target_id"]))
            r["released_at"], r["release_why"] = now, why
    return rows


# -------------------------------------------------------------------- sweep

def sweep(now: float | None = None) -> list[dict[str, Any]]:
    """Release what is due and return the rows the caller should CLOSE now.

    Due: a live, unkept row whose owner is gone (job revoked/expired = the
    job exited or timed out, pid vanished); a kept row past its TTL. Then
    every released row Neo opened that is not closed yet, with fewer than
    ``MAX_CLOSE_ATTEMPTS`` tries, is handed back (attempt counted)."""
    t = _now() if now is None else now
    with _conn() as c:
        live = [dict(r) for r in c.execute(
            "SELECT * FROM tab_owners WHERE released_at IS NULL").fetchall()]
        for r in live:
            if r.get("kept_until") is not None:
                if float(r["kept_until"]) <= t:
                    c.execute("UPDATE tab_owners SET released_at=?, release_why=?"
                              " WHERE target_id=?", (t, "kept_ttl", r["target_id"]))
            elif not owner_alive(r, t):
                c.execute("UPDATE tab_owners SET released_at=?, release_why=?"
                          " WHERE target_id=?", (t, "owner_gone", r["target_id"]))
        due = [dict(r) for r in c.execute(
            "SELECT * FROM tab_owners WHERE released_at IS NOT NULL AND opened=1"
            " AND closed_at IS NULL AND close_attempts < ?",
            (MAX_CLOSE_ATTEMPTS,)).fetchall()]
        for r in due:
            c.execute("UPDATE tab_owners SET close_attempts=close_attempts+1"
                      " WHERE target_id=?", (r["target_id"],))
        c.execute("DELETE FROM tab_owners WHERE released_at IS NOT NULL AND released_at < ?"
                  " AND (closed_at IS NOT NULL OR opened=0 OR close_attempts >= ?)",
                  (t - PRUNE_AFTER_SECS, MAX_CLOSE_ATTEMPTS))
    return due


def mark_closed(target_id: str) -> None:
    with _conn() as c:
        c.execute("UPDATE tab_owners SET closed_at=? WHERE target_id=?",
                  (_now(), target_id))


def any_pending() -> bool:
    """Anything a sweep could still act on (live rows or pending closes)."""
    with _conn() as c:
        return c.execute(
            "SELECT 1 FROM tab_owners WHERE released_at IS NULL OR"
            " (opened=1 AND closed_at IS NULL AND close_attempts < ?) LIMIT 1",
            (MAX_CLOSE_ATTEMPTS,)).fetchone() is not None


# -------------------------------------------------------------------- reads

def owned_targets(device_id: str) -> list[dict[str, Any]]:
    """The targets Neo still claims on ``device_id`` (live rows: owned or
    kept). The desktop app reaps any Neo-opened target NOT in this list —
    the orphans a server restart or a dead job left behind."""
    if not device_id:
        return []
    with _conn() as c:
        rows = c.execute(
            "SELECT target_id, task_number, owner, job_name, opened, kept_until,"
            " opened_at FROM tab_owners WHERE device_id=? AND released_at IS NULL"
            " ORDER BY opened_at", (device_id,)).fetchall()
    return [{"target_id": r["target_id"], "task": r["task_number"],
             "owner": r["owner"], "job": r["job_name"], "opened": bool(r["opened"]),
             "kept_until": r["kept_until"], "opened_at": r["opened_at"]}
            for r in rows]


def task_rows(task: int, requester: str) -> list[dict[str, Any]]:
    with _conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM tab_owners WHERE task_number=? AND requester=?"
            " ORDER BY opened_at", (int(task), (requester or "").strip().lower())
        ).fetchall()]
