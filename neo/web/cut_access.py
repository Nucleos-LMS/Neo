"""Everything that lets one person in, taken away: an admin removed them.

Web sign-ins, app links, the password and any reset link still in the mail,
paired computers, guest links and this person's notifications (:func:`cut_access`), and,
once they really are removed, what was still planned in their name: sends,
reminders, turns that go on later, posts that wait for a yes
(:func:`close_what_waits`). Their threads and data are not touched. Both are
safe to run twice and raise when a step could not be done.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from typing import Any, Iterable

from neo.core import passwords, web_sessions
from neo.core.db_telemetry import connect

log = logging.getLogger("neo.web.cut_access")


def cut_access(store: Any, email: str) -> None:
    who = web_sessions.addresses(store, email)
    web_sessions.end_everywhere(store, who)
    from neo.domain import org_apps
    for e in who:
        org_apps.revoke_app_tokens(e)
        passwords.clear_password(e, db=store)
    conn = connect(web_sessions._path(store), timeout=15)
    try:
        for e in who:
            _delete(conn, "password_reset_tokens", "lower(email)", e)
            _delete(conn, "push_subscriptions", "lower(user_email)", e)
        conn.commit()
    finally:
        conn.close()
    unpair_devices(who)
    # A link into one thread needs no account; it must not outlive this one.
    from neo.core import guest_links
    guest_links.revoke_all(store, who)


def close_what_waits(store: Any, who: Iterable[str], slack_ids: Iterable[str] = ()) -> None:
    """Call off what these addresses (one person's) had planned or held. It
    cannot be undone, so only after the removal itself went through."""
    who = [e.strip().lower() for e in who if e and e.strip()]
    conn = connect(web_sessions._path(store), timeout=15)
    try:
        for e in who:
            for table, column in (("scheduled_draft_sends", "created_by"),
                                  ("reminders", "user_email"),
                                  ("task_continuations", "user_email")):
                _run(conn, f"UPDATE {table} SET status = 'canceled' "  # noqa: S608
                           f"WHERE lower({column}) = ? AND status IN ('pending', 'paused')", e)
            _run(conn, "UPDATE email_reply_watches SET active = 0 "
                       "WHERE lower(owner_email) = ?", e)
        for i in ({*who} | {str(s).strip().lower() for s in slack_ids}) - {""}:
            # Held posts and mails, theirs to approve or asked for by them.
            for column in ("owner_id", "requester_id"):
                _run(conn, "UPDATE pending_approvals SET status = 'closed', held_reply = '', "  # noqa: S608
                           f"resolved_by = 'member removed' WHERE lower({column}) = ? "
                           "AND status IN ('pending', 'approved')", i)
            for column in ("owner", "requester"):
                _run(conn, "UPDATE pending_email_sends SET status = 'discarded', "  # noqa: S608
                           f"resolved_by = 'member removed' WHERE lower({column}) = ? "
                           "AND status IN ('pending', 'approved')", i)
        conn.commit()
    finally:
        conn.close()


def _delete(conn: sqlite3.Connection, table: str, column: str, value: str) -> None:
    _run(conn, f"DELETE FROM {table} WHERE {column} = ?", value)  # noqa: S608


def _run(conn: sqlite3.Connection, sql: str, value: str) -> None:
    try:
        conn.execute(sql, (value,))
    except sqlite3.OperationalError as e:
        if "no such table" not in str(e):
            raise


def unpair_devices(emails: Iterable[str]) -> int:
    """Unpair every computer these addresses own; how many that was."""
    from neo.core import devices
    from neo.web.routes import browser_session as bs
    me = {e.strip().lower() for e in emails}
    rows = bs._load_devices()
    mine = [r for r in rows if isinstance(r, dict) and
            str(r.get("owner") or r.get("user") or "").strip().lower() in me]
    if mine:
        # The pairing tokens: left in place, the app on that computer would
        # simply register itself again.
        bs._save_devices([r for r in rows if r not in mine])
    ids = {str(r.get("device_id") or "") for r in mine}
    conn = devices._conn()
    try:
        ids |= {str(r[0]) for e in me for r in conn.execute(
            "SELECT device_id FROM devices WHERE lower(owner_email) = ?", (e,))}
        ids.discard("")
    finally:
        conn.close()
    for d in ids:
        devices.delete_device(d)
        conn = devices._conn()
        try:
            for t in ("device_permissions", "device_commands",
                      "browser_device_picks", "browser_signin_devices"):
                _delete(conn, t, "device_id", d)
            conn.commit()
        finally:
            conn.close()
    return len(ids)


# What Neo was still going to do for them, and the value that ends it. Rows
# are kept: a status changes, nothing is deleted.
_CLOCKS = (
    ("reminders", "status = 'canceled'", "user_email", "status IN ('pending','paused')"),
    ("task_continuations", "status = 'canceled'", "user_email", "status = 'pending'"),
    ("scheduled_draft_sends", "status = 'canceled'", "created_by", "status = 'pending'"),
    ("email_reply_watches", "active = 0", "owner_email", "active = 1"),
    ("tasks", "self_driving = 0", "owner_email", "self_driving >= 1"),
    # Their yes to use someone's shared connection. Invited back, they ask again.
    ("connection_grants", "status = 'revoked'", "borrower_email", "status = 'active'"),
    # And the yeses they gave: back again, they are asked again.
    ("connection_grants", "status = 'revoked'", "owner_email", "status = 'active'"),
    # Their page has the switch to start a bot again.
    ("bots", "state = 'paused'", "owner_email", "state = 'active'"),
)


def stop_work(store: Any, email: str, *, grace: float = 3.0) -> None:
    """End what is under way or waiting to run for a removed person.

    Called once their row is gone. The checks where each thing fires
    (``removed_members.refused``) are what keeps it stopped; this makes it
    stop now, and keeps an old clock from starting again if they are invited
    back. Every step runs even when another fails; the first failure is
    raised at the end. Their threads, files and apps are not touched."""
    base = getattr(store, "_base", store)
    who = web_sessions.addresses(store, email)
    failed: list[Exception] = []

    def step(fn, *a) -> None:
        try:
            fn(*a)
        except Exception as e:  # noqa: BLE001 - the next step still has to run
            log.warning("stop_work: %s failed", getattr(fn, "__name__", fn), exc_info=True)
            failed.append(e)

    # Their open requests first: an answer being saved is waited for, so what it
    # gave them is there for the clocks below to take back.
    step(_close_requests, base, who)
    for clock in _CLOCKS:
        step(_stop_clock, base, who, *clock)
    # Their account first: while it runs it can change the queues read next.
    # Twice, as is the queue: a job may be about to start, a turn may queue one.
    step(_stop_accounts, base, who, grace)
    step(_set_jobs_aside, base, who)
    step(_stop_accounts, base, who, grace)
    step(_stop_running, base, who, grace)
    step(_set_jobs_aside, base, who)
    # An answer that was too slow to wait for above may have been saved since.
    step(_close_requests, base, who)
    for clock in _CLOCKS:
        if clock[0] == "connection_grants":
            step(_stop_clock, base, who, *clock)
    if failed:
        raise failed[0]


def _stop_clock(base: Any, who: list[str], table: str, change: str,
                column: str, live: str) -> None:
    marks = ",".join("?" * len(who))
    conn = connect(web_sessions._path(base), timeout=15)
    try:
        conn.execute(f"UPDATE {table} SET {change} "  # noqa: S608 - fixed tuple above
                     f"WHERE lower({column}) IN ({marks}) AND {live}", who)
        conn.commit()
    except sqlite3.OperationalError as e:
        if "no such table" not in str(e):
            raise
    finally:
        conn.close()


def _close_requests(base: Any, who: list[str]) -> None:
    from neo.domain import access_requests
    for e in who:
        access_requests.close_pending(base, e)


def _stop_accounts(base: Any, who: list[str], grace: float) -> None:
    """Where every member's turns run as an OS account of their own, all that
    account runs. This process can neither look into those nor signal them."""
    from neo.core import turn_user
    for name in {n for e in who if (n := base.turn_user_for(e))}:
        try:
            turn_user.stop_account(name, grace=grace)
        except KeyError:
            log.info("turn account %s is not on this server", name)


class _TooLong(ValueError):
    """It may well be a job; it is not read."""


def _read_object(path: Any) -> dict:
    """A small JSON object from a file the removed person could write: never
    wait on a pipe, never read without end. ValueError when it is not one."""
    import json
    import stat
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOCTTY)
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a plain file")
        raw = fh.read(_JOB_MAX + 1)
    if len(raw) > _JOB_MAX:
        raise _TooLong("too long")
    try:
        out = json.loads(raw)
    except RecursionError:
        raise ValueError("nested too deep") from None
    if not isinstance(out, dict):
        raise ValueError("not an object")
    return out


_JOB_MAX = 1_000_000
_QUEUES_SECS = 20.0


def _set_jobs_aside(base: Any, who: list[str]) -> None:
    """Their queued jobs that have not started, in every queue there is. The
    files stay, renamed, like a job that waited too long (tools/detach.py)."""
    from pathlib import Path

    from neo.core import paths, turn_user
    uids = set()
    for name in {n for e in who if (n := base.turn_user_for(e))}:
        try:
            uids.add(turn_user.pwd.getpwnam(name).pw_uid)
        except KeyError:
            pass
    queues = [Path(paths.jobs_dir()) / "spool"]
    for ws in Path(paths.workspace_base()).glob("*/"):
        queues.append(ws / turn_user.HOME_DIRNAME / ".echo-jobs" / "spool")
    # Whoever queues a job owns the entry: this server, or the asker's own
    # account. Another member's entries are not theirs and are not opened.
    may_be = uids | {os.getuid()}
    end = time.monotonic() + _QUEUES_SECS
    failed = 0
    entries = []
    for q in queues:
        try:
            entries += [q / n for n in sorted(os.listdir(q)) if n.endswith(".json")]
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            log.warning("job queue %s could not be read", q, exc_info=True)
            failed += 1

    def step_aside(entry: Path) -> None:
        nonlocal failed
        try:
            entry.rename(entry.with_name(entry.name + ".removed"))
        except FileNotFoundError:
            pass
        except OSError:
            log.warning("queued job %s could not be set aside", entry, exc_info=True)
            failed += 1

    for entry in entries:
        try:
            uid = entry.lstat().st_uid
            if uid not in may_be:
                continue
            if time.monotonic() > end:      # a queue stuffed to take for ever
                if uid in uids:
                    step_aside(entry)
                else:
                    failed += 1
                continue
            job = Path(_read_object(entry)["job_dir"]) / "job.json"
            said = _read_object(job)
            # Only a job still waiting; one that ran is owed its last clean-up.
            theirs = (str(said.get("requester") or "").strip().lower() in who
                      or uid in uids)
            if theirs and said.get("state") == "queued":
                step_aside(entry)
        except _TooLong:
            if uid in uids:
                step_aside(entry)
            else:
                log.warning("queued job %s is too long to read", entry)
                failed += 1
        except (KeyError, ValueError, TypeError, FileNotFoundError):
            continue            # not a job: nothing starts from it
        except OSError:
            log.warning("queued job %s could not be read", entry, exc_info=True)
            failed += 1
    if failed:
        raise RuntimeError(f"{failed} queued job(s) could not be set aside")


def _stop_running(base: Any, who: list[str], grace: float) -> None:
    """Turns running for them, and jobs they left running in any thread.

    A process says whom it was started for; one started for somebody else is
    never touched. One that does not say is theirs when it works in their own
    thread, unless somebody else's turn is running there."""
    from neo.core import paths
    from neo.web import task_lifecycle as tl
    running = {int(r["task_number"]): (r.get("requester") or "").strip().lower()
               for r in base.list_inflight_turns()}
    turns = {tn for tn, r in running.items() if r in who}
    own = {tn for tn in _threads_with_processes(base, who)
           if running.get(tn, who[0]) in ("", *who)}
    unsure = False
    for tn in sorted(turns | own):
        task = base.get_task(tn)

        def theirs(pid: int, tn: int = tn) -> bool:
            by = tl.process_requester(pid)
            if by:
                return by in who
            return tn in own or tl._is_worker_for(tl._proc_argv(pid), tn)

        out = tl.kill_task_processes(tn, tl.workspace_for(base, task) if task else None,
                                     grace=grace, only=theirs)
        unsure = unsure or out["scan_failed"] or bool(out["left"])
        if tn in turns or tn in own and tn in running:
            base.clear_turn_inflight(tn)
    # And what they started that works in a thread that is not theirs.
    out = tl.kill_task_processes(0, paths.workspace_base(), grace=grace,
                                 only=lambda pid: tl.process_requester(pid) in who)
    if unsure or out["scan_failed"] or out["left"]:
        raise RuntimeError("some running work could not be found or stopped")


def _threads_with_processes(base: Any, who: list[str]) -> set[int]:
    """Their own threads that have a process working in the thread's folder.
    One look at the process list, however many threads they have."""
    from pathlib import Path

    from neo.web import task_lifecycle as tl
    cwds = {c for d in os.listdir("/proc") if d.isdigit() and (c := tl._proc_cwd(d))}
    folders = {str(p) for c in cwds for p in (Path(c), *Path(c).parents)}
    marks = ",".join("?" * len(who))
    conn = connect(web_sessions._path(base), timeout=15)
    try:
        rows = conn.execute(
            "SELECT task_number, thread_ts FROM tasks "
            f"WHERE lower(owner_email) IN ({marks})", who).fetchall()  # noqa: S608
    finally:
        conn.close()
    out = set()
    for tn, ts in rows:
        ws = tl.workspace_for(base, {"task_number": tn, "thread_ts": ts})
        if ws is not None and {str(ws), os.path.realpath(ws)} & folders:
            out.add(int(tn))
    return out
