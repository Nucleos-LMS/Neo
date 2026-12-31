"""Stopping a thread for real: delete, archive, restore, purge.

Deleting a thread must also stop everything it runs, or it comes back.
``DELETE /api/tasks/{n}`` used to
run one UPDATE — ``status = 'deleted'`` — which hid the row from one list
query and changed nothing else. Everything a thread owns kept running:

  * its ``neo.web.neo_worker`` subprocess, mid-turn, still writing;
  * its reminders, which re-dispatch into the thread on a clock (this is the
    one that actually kept resurrecting it — a 30-minute recurring reminder
    outlives any number of deletes);
  * its self-driving poller, which injects a turn after an idle window;
  * its scheduled draft sends, which fire outbound mail on a timer;
  * its email reply watches;
  * the Chrome tabs its browser runs opened on the owner's own machine.

So "delete" in the UI meant "hide", and anything with a clock attached
brought the thread back. This module is the other half: the state change
lives in ``storage.py``, stopping the work lives here, and the API calls
both so neither can happen without the other.

WHAT IT DOES NOT CATCH. Work is found by the thread's folder and by the
worker's command line, and where turns run as accounts of their own also by
what no open thread accounts for (``turn_user.stop_outside``): work that moved
away from every thread stops too. Work that moved into another open thread of
the same person counts as that thread's and stops with it. Where every turn
runs as this server's own account, work that moved away is not found, and
nothing reports it. Posts already handed to another service's queue stay queued too; those
are counted and named (``queued_posts_note``).

ARCHIVE and DELETE both stop the work — the difference is only what happens
to the row afterwards. Archived is kept forever and stays restorable; deleted
sits in a bin for ``PURGE_AFTER_DAYS`` and is then hard-deleted by the sweep.
Restore brings the row back but deliberately does NOT restart anything: the
workers were killed on the way out and self-driving stays off. The next
message is what makes a thread run again.

WHY SIGTERM FIRST, ALWAYS. ``social_browser`` registers an ``atexit`` hook
that closes every bridge tab the run opened on the requester's real Chrome.
SIGTERM lets that hook run; SIGKILL does not. Killing straight out would
leave stale automation tabs piling up on the owner's Mac — the exact failure
already recorded in ``tools/bridge_tab_gc.py``. So: TERM, a grace period,
then KILL only what refuses to go.
"""
from __future__ import annotations

import datetime
import json
import logging
import os
import shutil
import signal
import time
from pathlib import Path
from typing import Any, Iterable
from neo.core import paths as _neo_paths  # instance layout (NEO_DATA)

log = logging.getLogger("neo.web.task_lifecycle")

PURGE_AFTER_DAYS = 30

# Worker entrypoints that take the task number as their LAST argv token. The
# last-token rule is load-bearing: matching "1884" anywhere in the command
# line also matches task 18840 (see routes/tasks._live_worker_ages).
# neo.web.echo_worker: the pre-rename name, still spawned by a session
# worker that has not restarted since the Echo -> Neo rename (SHIMS.md).
_WORKER_MODULES = ("neo.web.neo_worker", "neo.web.echo_worker",
                   "neo.web.teams_worker")

# Never signal these, whatever a scan says.
_PROTECTED_PIDS = frozenset({0, 1})


# --------------------------------------------------------------------------- #
# Finding the processes a thread owns                                          #
# --------------------------------------------------------------------------- #

def _proc_read(pid: str | int, read):
    """What ``read`` gets from a process, None when nothing. Once its first
    thread has ended the process itself shows no folder, command or
    environment, while the rest of it runs on: any other thread still does."""
    try:
        got = read(f"/proc/{pid}")
    except OSError:     # "not allowed" too: said of an ended thread of our own
        got = None
    if got:
        return got
    try:
        tids = os.listdir(f"/proc/{pid}/task")
    except OSError:
        return None
    for tid in tids:
        if tid != str(pid):
            try:
                got = read(f"/proc/{pid}/task/{tid}")
            except PermissionError:
                return None         # really somebody else's
            except OSError:
                continue
            if got:
                return got
    return None


def _file_at(name: str):
    def read(at: str) -> bytes:
        with open(f"{at}/{name}", "rb") as fh:
            return fh.read()
    return read


def _proc_argv(pid: str | int) -> list[str]:
    raw = _proc_read(pid, _file_at("cmdline")) or b""
    return [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]


def _proc_cwd(pid: str | int) -> str | None:
    return _proc_read(pid, lambda at: os.readlink(f"{at}/cwd"))


def _is_ours(pid: str | int) -> bool:
    """Runs as this process's own account. The workers do; a turn account can
    give a process of its own any name it likes."""
    try:
        return os.stat(f"/proc/{pid}").st_uid == os.getuid()
    except OSError:
        return False


def _is_worker_for(argv: list[str], task_number: int) -> bool:
    if len(argv) < 2 or argv[-1] != str(task_number):
        return False
    return any(m in a for m in _WORKER_MODULES for a in argv)


def task_processes(task_number: int, workspace: Path | None = None) -> list[int] | None:
    """PIDs of every live process this thread owns.

    Two rules, both attributable — no ``pkill -f`` guessing:

      1. a worker module whose LAST argv token is exactly this task number;
      2. any process whose cwd is inside this task's workspace directory.

    Rule 2 is what catches the long tail the owner meant by "etc.": app-sandbox
    runs, nohup'd Playwright scripts, ffmpeg renders — anything a turn
    launched from its own working directory, which is all of them, because
    that is the cwd every spawned run inherits.

    Returns ``None`` if the scan itself failed (procfs unreadable). Callers
    MUST fail closed on None and treat it as "could not stop the work" rather
    than "nothing was running" — the same rule as ``_live_worker_ages``, for
    the same reason: the two look identical and mean the opposite.
    """
    try:
        pids = [d for d in os.listdir("/proc") if d.isdigit()]
    except OSError as e:
        log.warning("task %s: process scan failed (procfs unreadable): %r",
                    task_number, e)
        return None

    ws: str | None = None
    if workspace is not None:
        try:
            ws = str(Path(workspace).resolve())
        except OSError:
            ws = str(workspace)

    me = os.getpid()
    out: list[int] = []
    for pid in pids:
        n = int(pid)
        if n in _PROTECTED_PIDS or n == me:
            continue
        argv = _proc_argv(pid)
        if argv and _is_worker_for(argv, task_number) and _is_ours(pid):
            out.append(n)
            continue
        if ws:
            cwd = _proc_cwd(pid)
            # Exact dir or a child of it; the trailing separator stops
            # ".../thread-abc" from matching ".../thread-abcdef".
            if cwd and (cwd == ws or cwd.startswith(ws + os.sep)):
                out.append(n)
    return out


def _still_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def process_requester(pid: int) -> str:
    """Who the turn that started this process was for ("" when unknown). A turn
    passes it to everything it starts, detached jobs included."""
    env = (_proc_read(pid, _file_at("environ")) or b"").split(b"\0")
    for name in (b"NEO_REQUESTER=", b"ECHO_REQUESTER="):
        for line in env:
            if line.startswith(name) and line[len(name):].strip():
                return line[len(name):].decode("utf-8", "replace").strip().lower()
    return ""


def kill_task_processes(task_number: int, workspace: Path | None = None, *,
                        grace: float = 6.0, only=None) -> dict:
    """TERM every process this thread owns, wait ``grace`` seconds for the
    atexit hooks (bridge tabs!) to run, then KILL whatever is left.

    Re-verifies each pid against /proc immediately before signalling, so a
    pid recycled between the scan and the kill is never hit. ``only(pid)``
    narrows it further. ``left`` is what still runs after all that: it looks
    again each time, since a stopped process may have started another."""
    def running() -> list[int] | None:
        pids = task_processes(task_number, workspace)
        return pids if pids is None or only is None else [p for p in pids if only(p)]

    termed: list[int] = []
    killed: list[int] = []
    pids = running()
    if pids:
        _stop(pids, task_number, workspace, grace, termed, killed)
    asked = set(pids or ())
    for again in range(5):
        if not pids:
            break
        pids = running()
        if pids:
            # What was started meanwhile gets the same chance to tidy up, once.
            new = not again and not asked.issuperset(pids)
            _stop(pids, task_number, workspace, grace if new else None, termed, killed)
    left = running() if pids else pids
    if left:
        log.warning("task %s: %d process(es) still run after SIGKILL", task_number, len(left))
    if termed or killed:
        log.info("task %s: stopped %d process(es), %d needed SIGKILL",
                 task_number, len({*termed, *killed}), len(killed))
    return {"scan_failed": left is None, "terminated": termed, "killed": killed,
            "left": left or []}


def _stop(pids: list[int], task_number: int, workspace: Path | None,
          grace: float | None, termed: list[int], killed: list[int]) -> None:
    """One round: ask, wait ``grace`` seconds, force. None = force at once."""
    for pid in pids if grace is not None else ():
        if not _verify_target(pid, task_number, workspace):
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            termed.append(pid)
        except (ProcessLookupError, PermissionError) as e:
            log.info("task %s: SIGTERM %s skipped (%s)", task_number, pid, e)

    deadline = time.monotonic() + max(0.0, grace or 0.0)
    while time.monotonic() < deadline:
        if not any(_still_alive(p) for p in pids):
            break
        time.sleep(0.25)

    forced: list[int] = []
    for pid in pids:
        if not _still_alive(pid):
            continue
        if not _verify_target(pid, task_number, workspace):
            continue  # pid recycled during the grace window
        try:
            os.kill(pid, signal.SIGKILL)
            forced.append(pid)
        except (ProcessLookupError, PermissionError):
            pass
    killed.extend(forced)
    end = time.monotonic() + 1.0
    while time.monotonic() < end and any(
            _still_alive(p) and _verify_target(p, task_number, workspace) for p in forced):
        time.sleep(0.05)


def _stop_in_accounts(store: Any, task: dict, workspace: Path | None,
                      grace: float) -> list[str]:
    """Where turns run as accounts of their own, what works in this thread's
    folder under any of them. This process can neither look into those nor
    signal them. The account of a person who never had a part in the thread is
    not asked: it must not be able to hold up other people's threads.
    Returns the accounts where something may still run."""
    from neo.core import turn_user
    from neo.core.branding import primary_email
    if workspace is None or not turn_user.enabled():
        return []
    base, n = getattr(store, "_base", store), int(task["task_number"])
    people = {task.get("owner_email") or primary_email()}
    people |= {s.get("email") for s in base.list_task_shares(n)}
    people |= {m.get("author") for m in base.list_vulcan_messages(n, since_id=0)}
    people = {(p or "").strip().lower() for p in people}
    strangers = {row["username"] for row in base.list_turn_users()
                 if "@" in row["requester"] and row["requester"] not in people}
    # Its person may be unshared or have another address by now.
    strangers -= set(base.turn_users_of_task(n))
    ran_here = set(base.turn_users_of_task(n))
    failed = []
    for name in sorted(set(turn_user.pool()) - strangers):
        steps = [lambda: turn_user.stop_in_folder(name, workspace, grace=grace)]
        if name in ran_here:
            steps.append(lambda: turn_user.stop_outside(
                name, lambda: _open_threads(base, n), grace=grace))
        ok = False
        for step in steps:          # the second also covers the folder: it has the last word
            try:
                step()
                ok = True
            except KeyError:
                ok = True           # no such account on this server
                break
            except Exception:  # noqa: BLE001 - the next account still has to stop
                ok = False
                log.warning("work of %s in %s could not be stopped", name, workspace,
                            exc_info=True)
        if not ok:
            failed.append(name)
    return failed


def _open_threads(base: Any, but: int) -> Any:
    """What belongs to an open thread, this one not counted: the folders, and
    the crontab lines that start the background jobs in them. A thread that was
    handed on to an open one still has its jobs in its own folder."""
    from neo.core.turn_user import Open
    from tools import detach
    threads = {t["task_number"]: t for t in base.open_task_threads() if t["task_number"] != but}
    handed = {t["task_number"]: t for t in base.threads_handed_on() if t["task_number"] != but}
    is_open = set(threads)
    for n, t in handed.items():
        at, seen = n, set()
        while at in handed and at not in is_open and at not in seen:
            seen.add(at)
            at = handed[at]["next"]
        if at in is_open:
            threads.setdefault(n, t)
    folders = [str(ws) for t in threads.values() if (ws := workspace_for(base, t)) is not None]
    lines = [detach.pool_cron_line(p) for ws in folders
             for p in {ws, os.path.realpath(ws)}]
    return Open(folders, str(_neo_paths.workspace_base()), detach.CRON_TAG, lines)


def _verify_target(pid: int, task_number: int, workspace: Path | None) -> bool:
    """Re-read /proc at signal time: the pid must STILL match one of the two
    attribution rules. Guards the window between scanning and signalling."""
    if pid in _PROTECTED_PIDS or pid == os.getpid():
        return False
    argv = _proc_argv(pid)
    if argv and _is_worker_for(argv, task_number) and _is_ours(pid):
        return True
    if workspace is None:
        return False
    try:
        ws = str(Path(workspace).resolve())
    except OSError:
        ws = str(workspace)
    cwd = _proc_cwd(pid)
    return bool(cwd and (cwd == ws or cwd.startswith(ws + os.sep)))


# --------------------------------------------------------------------------- #
# Stopping the clocks                                                          #
# --------------------------------------------------------------------------- #

def _cancel_clocks(store: Any, task_number: int) -> dict:
    """Cancel everything that would re-dispatch into this thread on a timer.

    This is the half that actually answers "it keeps coming back": a
    recurring reminder is a clock OUTSIDE the thread pointing INTO it, so no
    amount of deleting the thread stops it."""
    base = getattr(store, "_base", store)
    out: dict = {}
    with base._conn() as c:
        for table, label in (
            ("reminders", "reminders"),
            ("scheduled_draft_sends", "scheduled_sends"),
        ):
            try:
                cur = c.execute(
                    f"UPDATE {table} SET status = 'canceled' "  # noqa: S608 — fixed tuple
                    "WHERE task_number = ? AND status = 'pending'",
                    (task_number,),
                )
                if cur.rowcount:
                    out[label] = cur.rowcount
            except Exception as e:  # noqa: BLE001 — one clock must not block the rest
                log.warning("task %s: cancel %s failed: %r", task_number, table, e)
        try:
            cur = c.execute(
                "UPDATE email_reply_watches SET active = 0 "
                "WHERE task_number = ? AND active = 1",
                (task_number,),
            )
            if cur.rowcount:
                out["email_watches"] = cur.rowcount
        except Exception as e:  # noqa: BLE001
            log.warning("task %s: deactivate reply watches failed: %r", task_number, e)
        # Belt and braces with the UPDATE in soft_delete_task/archive_task:
        # the poller reads this column directly, and a thread that is being
        # stopped must not be able to inject one more turn on the way out.
        try:
            c.execute("UPDATE tasks SET self_driving = 0 WHERE task_number = ?",
                      (task_number,))
        except Exception as e:  # noqa: BLE001
            log.warning("task %s: disarm self_driving failed: %r", task_number, e)
    return out


def workspace_for(store: Any, task: dict) -> Path | None:
    try:
        from neo.web.routes.tasks import _resolve_workspace
        return _resolve_workspace(task)
    except Exception:  # noqa: BLE001 — a stripped env must still stop processes
        thread_ts = task.get("thread_ts")
        if thread_ts:
            base = str(_neo_paths.workspace_base())
            return Path(base) / f"thread-{thread_ts.replace('.', '_')}"
        return None


def _queued_posts(store: Any, task_number: int) -> dict[str, int]:
    """Posts of this thread that wait in another service's own queue, by the
    kind of card. Such a card says so itself: ``<type>_scheduled``,
    ``<type>_post_ids`` and ``<type>_due_at``."""
    base = getattr(store, "_base", store)
    cards = {}
    for row in base.list_vulcan_messages(task_number, since_id=0):
        if row.get("draft_id"):
            cards[row["draft_id"]] = row
    posts: dict[str, set] = {}
    for row in cards.values():
        try:
            meta = json.loads(row.get("draft_meta_json") or "{}")
        except (ValueError, TypeError):
            continue
        kind = str(meta.get("type") or "").lower() if isinstance(meta, dict) else ""
        ids = meta.get(f"{kind}_post_ids") if kind else None
        if isinstance(ids, list) and meta.get(f"{kind}_scheduled") and still_waiting(
                meta.get(f"{kind}_due_at")):
            posts.setdefault(kind, set()).update(str(i) for i in ids if i)
        part = meta.get(f"{kind}_part_planned") if kind else None
        if isinstance(part, dict) and still_waiting(meta.get(f"{kind}_due_at")):
            posts.setdefault(kind, set()).update(str(i) for i in part.get("posts") or [] if i)
    return {kind: len(ids) for kind, ids in posts.items() if ids}


def still_waiting(due_at: Any) -> bool:
    """A time not known counts as waiting: never assume a post is out."""
    try:
        due = datetime.datetime.strptime(str(due_at), "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return True
    return due.replace(tzinfo=datetime.timezone.utc).timestamp() > time.time()


def queued_posts_note(store: Any, task_number: int, *, card_stays: bool = True) -> str:
    """What to tell the person about posts that will still go out. "" = none."""
    from neo.core.integrations_registry import get_integration
    from neo.web.routes.tasks import _DRAFT_TYPE_CONNECTION
    said = []
    for kind, n in sorted(_queued_posts(store, task_number).items()):
        app = get_integration(_DRAFT_TYPE_CONNECTION.get(kind, kind))
        name = app.display_name if app else kind.capitalize()
        one = n == 1
        said.append(
            f"{n} {'post' if one else 'posts'} from this thread {'is' if one else 'are'} "
            f"still queued in {name} and will go out. To cancel {'it' if one else 'them'}, "
            + ("discard the card in this thread, or " if card_stays else "")
            + f"delete {'it' if one else 'them'} in {name}.")
    return " ".join(said)


def stop_task_work(store: Any, task: dict, *, grace: float = 6.0,
                   card_stays: bool = True, keep_jobs: bool = False) -> dict:
    """Everything that has to stop when a thread leaves the live list.

    ``keep_jobs``: another thread takes over what runs in this one's folder, so
    only its own turn is stopped.

    ``not_stopped`` and ``still_queued`` in the report are for the person: work
    that may still run, and posts that will still go out.

    Safe to call twice — every step is idempotent. Called by BOTH archive and
    delete, because "stop the work" is what both of them mean."""
    task_number = int(task["task_number"])
    ws = None if keep_jobs else workspace_for(store, task)
    report: dict = {"task_number": task_number}
    # The accounts first: what is theirs is out of reach for the second step.
    accounts = _stop_in_accounts(store, task, ws, grace)
    done = report["processes"] = kill_task_processes(task_number, ws, grace=grace)
    if accounts or done["scan_failed"] or done["left"]:
        report["not_stopped"] = (
            "Something in this thread may still be running: it could not be "
            "stopped. Try again, or ask an administrator.")
    report["clocks"] = _cancel_clocks(store, task_number)
    try:
        note = queued_posts_note(store, task_number, card_stays=card_stays)
    except Exception:  # noqa: BLE001 - the thread still has to leave the list
        log.warning("task %s: queued posts could not be counted", task_number, exc_info=True)
        note = ("Posts from this thread that are already scheduled in another service "
                "may still go out. Check there.")
    if note:
        report["still_queued"] = note
    return report


# --------------------------------------------------------------------------- #
# Purge                                                                        #
# --------------------------------------------------------------------------- #

def _workspace_is_purgeable(ws: Path) -> bool:
    """True only for a path that is genuinely a task workspace under a known
    base. This function is the whole safety of the rmtree below, so it is
    deliberately narrow: an absolute, resolved path, at least two levels
    deep, whose own name starts with 'thread-' or 'task-', and which sits
    directly under a recognised workspace base."""
    try:
        p = ws.resolve()
    except OSError:
        return False
    if not p.is_absolute() or len(p.parts) < 3:
        return False
    if not (p.name.startswith("thread-") or p.name.startswith("task-")):
        return False
    bases = {
        Path(_neo_paths.workspace_base()),
        Path("/tmp/neo-web-workspaces"),
    }
    try:
        return any(p.parent == b.resolve() for b in bases)
    except OSError:
        return False


class StillRunning(RuntimeError):
    """Its work could not be stopped, so its files must stay."""


def purge_task(store: Any, task: dict, *, grace: float = 6.0) -> dict:
    """HARD delete: stop the work, drop every task-keyed row, remove the
    workspace directory. Irreversible — the caller is responsible for having
    asked.

    Order matters. The processes die FIRST: deleting the rows out from under
    a live worker leaves it writing into a thread that no longer exists, and
    removing the workspace under it is worse."""
    task_number = int(task["task_number"])
    report = stop_task_work(store, task, grace=grace, card_stays=False)
    if report.get("not_stopped"):
        raise StillRunning(report["not_stopped"] + " The thread was not deleted.")
    report["rows"] = store.purge_task(task_number)
    ws = workspace_for(store, task)
    if ws is not None and ws.exists() and _workspace_is_purgeable(ws):
        try:
            shutil.rmtree(ws)
            report["workspace"] = str(ws)
        except OSError as e:
            log.warning("task %s: workspace rmtree failed: %r", task_number, e)
            report["workspace_error"] = str(e)[:160]
    elif ws is not None and ws.exists():
        # Refusing is the right outcome: a path we cannot positively identify
        # as a task workspace is not something to rmtree on a UI button.
        log.warning("task %s: refusing to remove unrecognised workspace %s",
                    task_number, ws)
        report["workspace_kept"] = str(ws)
    return report


_purge_failed: dict[int, float] = {}    # thread -> when its purge last failed


def purge_expired(store: Any, *, now: int | None = None,
                  after_days: int | None = None, limit: int = 50) -> list[int]:
    """The 30-day sweep over the Deleted bin. System context only.

    Capped per pass so one sweep can never spend minutes inside the event
    loop's thread pool; the next tick picks up the remainder. Threads whose
    purge failed come last, or enough of them would hold up all others."""
    base = getattr(store, "_base", store)
    days = PURGE_AFTER_DAYS if after_days is None else int(after_days)
    due = base.tasks_due_for_purge(now=now, after_days=days)
    for gone in _purge_failed.keys() - set(due):
        del _purge_failed[gone]
    due = sorted(due, key=lambda tn: _purge_failed.get(tn, 0.0))[:limit]
    done: list[int] = []
    for tn in due:
        task = base.get_task(tn)
        if not task:
            continue
        try:
            purge_task(base, task)
            done.append(tn)
            _purge_failed.pop(tn, None)
        except Exception as e:  # noqa: BLE001 — one bad row must not stall the sweep
            log.warning("auto-purge of task %s failed: %r", tn, e)
            _purge_failed[tn] = time.time()
    if done:
        log.info("auto-purged %d task(s) past the %d-day window: %s",
                 len(done), days, done)
    return done


def days_until_purge(task: dict, *, now: int | None = None,
                     after_days: int | None = None) -> int | None:
    """Whole days left before the auto-purge takes this one, for the warning
    the Deleted tab shows. None for a task that is not soft-deleted.

    Rounds UP, and floors at 0: "0 days left" is honest for a thread the next
    sweep will take, where "in 0 days" dressed up as a whole day is not."""
    deleted_at = int(task.get("deleted_at") or 0)
    if deleted_at <= 0:
        return None
    days = PURGE_AFTER_DAYS if after_days is None else int(after_days)
    ts = int(now if now is not None else time.time())
    remaining = (deleted_at + days * 86400) - ts
    if remaining <= 0:
        return 0
    return max(0, -(-remaining // 86400))


def bulk(store: Any, action: str, task_numbers: Iterable[int], *,
         grace: float = 6.0) -> dict:
    """Apply one lifecycle action to many threads — the multi-select path.

    Per-task failures are collected, never raised: selecting twelve threads
    and having the whole batch abort on the one that lost a race is not a
    useful outcome."""
    valid = {"archive", "delete", "restore", "purge"}
    if action not in valid:
        raise ValueError(f"unknown action {action!r} (expected one of {sorted(valid)})")
    ok: list[int] = []
    failed: dict = {}
    notes: dict = {"not_stopped": {}, "still_queued": {}}

    def note(tn: int, report: dict) -> None:
        for what, said in notes.items():
            if report.get(what):
                said[tn] = report[what]
    for tn in task_numbers:
        try:
            tn = int(tn)
        except (TypeError, ValueError):
            continue
        task = store.get_task(tn)
        if not task:
            failed[tn] = "not_found"
            continue
        try:
            if action == "purge":
                note(tn, purge_task(store, task, grace=grace))
                changed = True
            elif action == "restore":
                changed = store.restore_task(tn)
            else:
                note(tn, stop_task_work(store, task, grace=grace))
                changed = (store.archive_task(tn) if action == "archive"
                           else store.soft_delete_task(tn))
            if changed:
                ok.append(tn)
            else:
                failed[tn] = "no_change"
        except Exception as e:  # noqa: BLE001
            log.warning("bulk %s failed on task %s: %r", action, tn, e)
            failed[tn] = str(e)[:160]
    return {"action": action, "ok": ok, "failed": failed,
            **{what: said for what, said in notes.items() if said}}
