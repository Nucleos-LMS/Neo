"""Task continuations — "end my turn now, wake my thread when the work is done."

The super admin: *"the point of that build was actually to let a
thread run and finish its long task... the whole actually failed at its goal.
I'd like a plan to fix it"* — and then "Both" (build this, and run the interim).

WHY. The cap-wrapup build fixed how a turn ENDS: near the 30-minute
cap the model is queried to wrap up, detaches its long work, and replies. But
the moment the reply posts, the thread is invisible to every poller — the
reaper only re-dispatches UNANSWERED turns. So "detach and end gracefully"
meant the detached batch finished into silence: nothing collected its results
or launched the next stage. The only thing that ever filled that hole was
ungated cron/supervisor machinery, which is exactly what must not exist.

WHAT. A continuation is a wake a turn registers on ITS OWN task: re-enter the
thread as a real turn (same dispatch as a fired reminder — composer contract,
reaper retry, the works) carrying a short directive ("wave 5 finished — post
results, launch wave 6"). It fires EARLY when a watched PID exits or a watched
file appears, and ALWAYS by its deadline, so a hung worker can't strand the
thread a second time.

THREE RULES THE DESIGN REFUSES TO GET WRONG.

**One firing per row.** A continuation never repeats. The woken turn registers
the NEXT wake itself, so a chain is a series of deliberate steps, each visible
in the thread, never a standing loop. (Repeating schedules already exist —
that is what reminders are for.)

**No count limit.** A chain may run as long as it is getting work done. The
only stop is a stuck loop, and that lives in neo.core.auto_continue: several
automatic pickups in a row that achieved nothing pause the automatic ones.

**Scope is the turn's own task.** Registration happens through the turn-scoped
store (the same token-gated surface as reminders), so a turn can only wake the
task it is already in, as the requester it already serves. The sweep-side
deliverer dispatches with the same authorship rules as a fired reminder.

PID watching is advisory: os.kill(pid, 0) can miss a reused PID or a process
owned by another user (EPERM reads as "alive"). That is fine — the deadline is
the contract; the PID/file watch only makes the wake PROMPT.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Callable

log = logging.getLogger("continuations")

# A deadline keeps the sweep honest; cap it so "wake me in a month" can't park
# a silent obligation nobody remembers. Long horizons belong to reminders.
MAX_DEADLINE_SECS = 24 * 3600
MIN_DEADLINE_SECS = 60


class ContinuationError(ValueError):
    """A continuation could not be registered as asked."""


def _base(store: Any):
    return store._base if hasattr(store, "_base") else store


def schedule(store: Any, *, user_email: str, task_number: int,
             directive: str, deadline_secs: int,
             wait_pid: int | None = None, wait_file: str | None = None,
             created_by: str | None = None, now: int | None = None) -> dict:
    """Register one wake on a task. ``deadline_secs`` is relative — the wake
    fires by then no matter what; ``wait_pid`` / ``wait_file`` only move it
    earlier. Returns the stored row."""
    import time as _time

    b = _base(store)
    ts = int(now if now is not None else _time.time())
    text = (directive or "").strip()
    if not text:
        raise ContinuationError("a continuation needs a directive — the woken "
                                "turn must know what to do")
    if not (user_email or "").strip():
        raise ContinuationError("a continuation needs a requester")
    if not task_number:
        raise ContinuationError("a continuation needs a task to wake")
    secs = int(deadline_secs)
    if not (MIN_DEADLINE_SECS <= secs <= MAX_DEADLINE_SECS):
        raise ContinuationError(
            f"deadline_secs must be {MIN_DEADLINE_SECS}..{MAX_DEADLINE_SECS} "
            f"(got {secs}); use a reminder for longer horizons")
    if wait_file and not os.path.isabs(str(wait_file)):
        raise ContinuationError("wait_file must be an absolute path")

    cid = b.create_continuation(
        user_email=user_email.strip().lower(), task_number=int(task_number),
        directive=text, deadline_at=ts + secs,
        wait_pid=wait_pid, wait_file=wait_file,
        created_by=created_by or user_email, now=ts,
    )
    return {"id": cid, "task_number": int(task_number), "directive": text,
            "deadline_at": ts + secs, "wait_pid": wait_pid,
            "wait_file": wait_file}


def for_task(store: Any, task_number: int, *,
             user_email: str | None = None) -> list[dict]:
    return _base(store).list_continuations(
        task_number=int(task_number), user_email=user_email,
        status=("pending",))


def cancel(store: Any, cont_id: int, *,
           user_email: str | None = None) -> bool:
    return _base(store).cancel_continuation(int(cont_id),
                                            user_email=user_email)


def _pid_gone(pid: int) -> bool:
    """True only when the PID demonstrably no longer exists. EPERM means a
    live process we can't signal — that is 'alive', not 'gone'."""
    try:
        os.kill(int(pid), 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except Exception:  # noqa: BLE001 — unknowable reads as alive; deadline backstops
        return False


def _due_trigger(row: dict, ts: int) -> str | None:
    """What (if anything) makes this row due right now."""
    pid = row.get("wait_pid")
    if pid and _pid_gone(int(pid)):
        return "pid"
    f = row.get("wait_file")
    if f and os.path.exists(str(f)):
        return "file"
    if ts >= int(row.get("deadline_at") or 0):
        return "deadline"
    return None


def fire_due(store: Any, deliver: Callable[[dict, str], bool],
             *, now: int | None = None) -> int:
    """Fire every pending continuation whose watch tripped or deadline passed.

    ``deliver(row, trigger)`` dispatches the wake turn; falsy/raise leaves the
    row PENDING for the next sweep (a wake nobody received has not happened).
    """
    import time as _time

    b = _base(store)
    ts = int(now if now is not None else _time.time())
    fired = 0
    for row in b.list_continuations(status=("pending",), limit=200):
        cid = row.get("id")
        trigger = _due_trigger(row, ts)
        if not trigger:
            continue
        try:
            ok = bool(deliver(row, trigger))
        except Exception as e:  # noqa: BLE001 — one bad row can't stop the rest
            log.warning("continuation %s delivery crashed: %s", cid, e)
            continue
        if not ok:
            log.warning("continuation %s not delivered; leaving pending", cid)
            continue
        fired += 1
        b.mark_continuation(cid, status="fired", trigger=trigger, fired_at=ts)
    return fired
