"""Scheduled jobs — Neo's business schedules as PRODUCT DATA (E1).

Previously, the hourly triage, the email poll, the meeting sync and
the anti-pattern monitor ran as host-level systemd timers: invisible to the
product, invisible to the dashboard, a failed one a silent ``systemctl``
state (the meeting sync sat in *failed* for days once and nobody saw it).
Avery's framing: "certainly not its own thinking layer, or cron
jobs; those should be scheduled tasks."

Now each is a row in ``scheduled_jobs`` — what it runs, how often, in which
window — executed by the session worker (which already runs as the service
user with the same env the timers had), with last run / status /
duration / error recorded on the row and the last runs kept in
``scheduled_job_runs``. The Scheduled tab shows them; a super admin can pause
one. The systemd timers are disabled once this is live; their unit files stay
on disk so the revert is one ``systemctl enable --now``.

Nothing here decides WHAT a job does — the scripts are unchanged. This is
only the clock and the ledger.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from neo.core.config import setting
import subprocess
import time
from datetime import datetime
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from neo.core import paths as _paths

# A placeholder, not a path: seed rows stay install-agnostic and run_job swaps
# in Neo's venv interpreter (paths.venv_python()) at run time.
_PY = "python"

log = logging.getLogger("neo.scheduled_jobs")

# The host timers this replaces, verbatim from their unit files. An app that
# needs the clock adds its own row: see seed_jobs().
SEED_JOBS: list[dict[str, Any]] = [
    {"slug": "triage", "display_name": "Hourly inbox triage",
     "argv": [_PY, "-m", "neo.domain.triage"], "cwd": ".",
     "every_secs": 3600, "active_days": "Mon-Fri", "active_hours": "7-22",
     "tz": "America/Los_Angeles", "timeout_secs": 1800, "origin": "neo-triage.timer"},
    {"slug": "email_poll", "display_name": "Email poll (the echo@ inbox)",
     "argv": [_PY, "-m", "neo.channels.email.poll"], "cwd": ".",
     "every_secs": 120, "active_days": None, "active_hours": None, "tz": None,
     "timeout_secs": 600, "origin": "neo-email.timer"},
    {"slug": "anti_pattern_monitor", "display_name": "Anti-pattern monitor",
     "argv": [_PY, "tools/anti_pattern_monitor.py"], "cwd": ".",
     "every_secs": 900, "active_days": None, "active_hours": None, "tz": None,
     "timeout_secs": 600, "origin": "neo-monitor.timer"},
    # Lane 9: not a migrated timer — born as product data. Posts
    # the last-24h turn_audit + promotion-refusal digest to the super admins'
    # dedicated tasks each morning; "all quiet" on zero rows.
    {"slug": "audit_digest", "display_name": "Daily audit digest (super admins)",
     "argv": [_PY, "tools/audit_digest.py"], "cwd": ".",
     "every_secs": 86400, "active_days": None, "active_hours": "6-9",
     "tz": "America/Los_Angeles", "timeout_secs": 300, "origin": "lane9-2026-11-02"},
    # Bots Phase 2: fire due rhythms, watch team threads, govern budgets.
    {"slug": "bots_tick", "display_name": "Bots tick (rhythms, team watcher, budget)", "argv": [_PY, "-m", "neo.domain.bots_loop", "--tick"], "cwd": ".", "every_secs": 60, "active_days": None, "active_hours": None, "tz": None, "timeout_secs": 120, "origin": "bots-p2-2026-11-22"},
    # Settings > Storage. Walks no folders: compares totals, starts a cleaning when due.
    {"slug": "storage_check", "display_name": "Storage check (temporary files)",
     "argv": [_PY, "tools/neo_storage.py", "check"], "cwd": ".", "every_secs": 60,
     "active_days": None, "active_hours": None, "tz": None, "timeout_secs": 60,
     "origin": "storage-2026-12-30"},
]

_DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def enabled() -> bool:
    """The worker's switch. Off means the host timers are still the clock."""
    return setting("SCHEDULED_JOBS", "1").strip() not in ("0", "no", "false", "")


# --- the window ---------------------------------------------------------------

def _days(spec: Optional[str]) -> Optional[set[int]]:
    if not spec:
        return None
    out: set[int] = set()
    for part in spec.split(","):
        part = part.strip().lower()
        if "-" in part:
            a, b = (p.strip()[:3] for p in part.split("-", 1))
            ia, ib = _DAYS[a], _DAYS[b]
            out.update(range(ia, ib + 1) if ia <= ib else list(range(ia, 7)) + list(range(0, ib + 1)))
        elif part:
            out.add(_DAYS[part[:3]])
    return out


def _hours(spec: Optional[str]) -> Optional[tuple[int, int]]:
    if not spec:
        return None
    a, b = spec.split("-", 1)
    return int(a), int(b)


def in_window(job: dict, now: Optional[float] = None) -> bool:
    """Is ``now`` inside the job's active days/hours in its own zone? A job
    with no window is always inside it. Hours are inclusive on both ends,
    like systemd's ``7..22``."""
    days, hours = _days(job.get("active_days")), _hours(job.get("active_hours"))
    if days is None and hours is None:
        return True
    tz = ZoneInfo(job.get("tz") or "UTC")
    local = datetime.fromtimestamp(now if now is not None else time.time(), tz)
    if days is not None and local.weekday() not in days:
        return False
    if hours is not None and not (hours[0] <= local.hour <= hours[1]):
        return False
    return True


def is_due(job: dict, now: Optional[float] = None) -> bool:
    now = now if now is not None else time.time()
    if not job.get("enabled", True):
        return False
    if not in_window(job, now):
        return False
    nxt = job.get("next_run_at")
    return nxt is None or now >= float(nxt)


def schedule_label(job: dict) -> str:
    every = int(job.get("every_secs") or 0)
    if every % 3600 == 0:
        n = every // 3600
        base = "Hourly" if n == 1 else f"Every {n} hours"
    elif every % 60 == 0:
        n = every // 60
        base = "Every minute" if n == 1 else f"Every {n} min"
    else:
        base = f"Every {every}s"
    parts = [base]
    if job.get("active_days"):
        parts.append(str(job["active_days"]).replace("Mon-Fri", "weekdays"))
    if job.get("active_hours"):
        a, b = _hours(job["active_hours"])  # type: ignore[misc]
        fmt = lambda h: f"{h % 12 or 12}{'am' if h < 12 else 'pm'}"  # noqa: E731
        tz = job.get("tz") or "UTC"
        short = {"America/Los_Angeles": "PT", "America/New_York": "ET", "UTC": "UTC"}.get(tz, tz)
        parts.append(f"{fmt(a)}–{fmt(b)} {short}")
    return ", ".join(parts)


# --- the ledger ---------------------------------------------------------------

def seed_jobs() -> list[dict[str, Any]]:
    """Neo's own jobs, then the ones shipped apps bring. An app can never
    replace one of Neo's."""
    from neo.core import app_capabilities

    taken = {job["slug"] for job in SEED_JOBS}
    return SEED_JOBS + [job for job in app_capabilities.scheduled_jobs()
                        if job.get("slug") not in taken]


def ensure_seeded(store: Any) -> int:
    """Make sure every seed job has a row. Never touches a row's enabled
    flag, next run or history — a paused job stays paused across restarts."""
    n = 0
    for seed in seed_jobs():
        if store.upsert_scheduled_job(dict(seed)):
            n += 1
    return n


# A job's own log lines are the only record of what it did (which mail the
# email poll answered, why a triage skipped). capture_output kept them off the
# journal entirely on success: the email channel was invisible in
# the session worker's journal from the move until recently.
FORWARD_MAX_LINES = 400
FORWARD_MAX_CHARS = 64_000
_job_log = logging.getLogger("scheduled_jobs.output")


def forward_output(slug: str, stdout: Any, stderr: Any) -> int:
    """Re-log a finished job's stdout/stderr into this process's log (the
    journal), one line per record, prefixed ``[slug]``. Bounded: the newest
    FORWARD_MAX_LINES lines / FORWARD_MAX_CHARS characters, with a note when
    trimmed. Returns the number of lines forwarded. Never raises."""
    try:
        lines: list[str] = []
        for chunk in (stdout, stderr):
            if isinstance(chunk, bytes):
                chunk = chunk.decode("utf-8", "replace")
            if chunk:
                lines.extend(ln for ln in str(chunk).splitlines() if ln.strip())
        dropped = 0
        if len(lines) > FORWARD_MAX_LINES:
            dropped = len(lines) - FORWARD_MAX_LINES
            lines = lines[-FORWARD_MAX_LINES:]
        total, keep = 0, []
        for ln in reversed(lines):
            total += len(ln)
            if total > FORWARD_MAX_CHARS:
                break
            keep.append(ln)
        dropped += len(lines) - len(keep)
        if dropped:
            _job_log.info("[%s] (%d earlier output lines not forwarded)", slug, dropped)
        for ln in reversed(keep):
            _job_log.info("[%s] %s", slug, ln[:2000])
        return len(keep)
    except Exception:  # noqa: BLE001 — logging must never fail a job
        return 0


def run_job(store: Any, job: dict, *, root=None,
            runner: Callable[..., Any] = subprocess.run,
            now: Callable[[], float] = time.time) -> dict:
    """Run one job's script to completion and record the outcome on its row.
    Returns the record. Never raises: a job that cannot even start is an
    'error' row, which is the whole point."""
    root = _paths.home() if root is None else root
    argv = job.get("argv") or []
    if isinstance(argv, str):
        argv = json.loads(argv)
    argv = list(argv)
    if argv and argv[0] == _PY:
        argv[0] = _paths.venv_python()
    argv = [str(root / a) if (i == 0 or a.endswith(".py")) and not os.path.isabs(a) else a
            for i, a in enumerate(argv)]
    cwd = str(root / (job.get("cwd") or "."))
    timeout = int(job.get("timeout_secs") or 1800)
    started = now()
    status, error = "ok", None
    try:
        res = runner(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        forward_output(job["slug"], res.stdout, res.stderr)
        if res.returncode != 0:
            status = "error"
            tail = (res.stderr or res.stdout or "").strip()
            error = f"exit {res.returncode}: {tail[-1500:]}"
    except subprocess.TimeoutExpired as e:
        forward_output(job["slug"], e.stdout, e.stderr)
        status, error = "timeout", f"no exit after {timeout}s"
    except Exception as e:  # noqa: BLE001
        status, error = "error", f"{type(e).__name__}: {str(e)[:1500]}"
    finished = now()
    rec = {"slug": job["slug"], "started_at": int(started),
           "duration_ms": int((finished - started) * 1000), "status": status,
           "error": error, "next_run_at": int(finished) + int(job.get("every_secs") or 0)}
    try:
        store.record_scheduled_job_run(**rec)
    except Exception as e:  # noqa: BLE001 — the run happened; log and move on
        log.warning("scheduled_jobs: could not record %s: %s", job["slug"], e)
    (log.warning if status != "ok" else log.info)(
        "scheduled_jobs: %s %s in %dms%s", job["slug"], status, rec["duration_ms"],
        f" — {error[:200]}" if error else "")
    return rec


async def run_loop(store: Any, *, interval: float = 30.0,
                   runner: Callable[..., Any] = run_job,
                   now: Callable[[], float] = time.time,
                   ticks: Optional[int] = None) -> int:
    """The clock: every ``interval`` seconds run every due job, one at a time
    (two jobs never overlap, and a job never overlaps itself). ``ticks``
    bounds the loop for tests. Returns how many runs happened."""
    try:
        ensure_seeded(store)
    except Exception as e:  # noqa: BLE001
        log.warning("scheduled_jobs: seeding failed: %s", e)
    runs = 0
    n = 0
    while ticks is None or n < ticks:
        n += 1
        try:
            for job in store.list_scheduled_jobs():
                if is_due(job, now()):
                    await asyncio.to_thread(runner, store, job)
                    runs += 1
        except Exception as e:  # noqa: BLE001 — the clock must survive
            log.warning("scheduled_jobs: tick failed: %s", e)
        await asyncio.sleep(interval)
    return runs
