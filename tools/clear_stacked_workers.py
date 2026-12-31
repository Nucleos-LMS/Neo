#!/usr/bin/env python3
"""Clear DUPLICATE neo_worker processes for a task, keeping the newest.

Why this exists as a tool instead of a hand-run `pkill`: one
task stacked three workers (reaper "attempt 4"). Stacked workers clobber each
other's output jsonl, so every run's reply is thrown away and the task never
answers. The remediation is mechanical, but `pkill -f` is a blunt instrument
that will happily match more than you meant.

Safety properties, so this can be granted narrowly:
  * ONLY signals processes whose /proc/<pid>/cmdline contains
    "neo.web.neo_worker" (or its pre-rename name "neo.web.echo_worker") AND whose LAST argv token is exactly the task number.
    Anything else on the box is untouchable by this script, by construction.
  * Never kills the newest worker for a task -- there is always a survivor to
    finish the turn (use --all-for-task to override).
  * SIGTERM, grace, then SIGKILL only for what refuses to go.
  * --dry-run prints the plan and changes nothing.

Usage:
  clear_stacked_workers.py 2590            # keep newest, TERM the rest
  clear_stacked_workers.py --scan          # report every task with duplicates
  clear_stacked_workers.py 2590 --dry-run
"""
from __future__ import annotations

import argparse
import os
import signal
import sys
import time

# A worker spawned before the neo_worker rename still names the old module;
# both are the same worker (same set as neo/web/task_lifecycle.py).
WORKER_MODULES = ("neo.web.neo_worker", "neo.web.echo_worker")


def _procs():
    """(pid, task_number, age_secs) for every live neo_worker."""
    try:
        with open("/proc/uptime", "rb") as fh:
            uptime = float(fh.read().split()[0])
    except OSError:
        return None
    hz = os.sysconf("SC_CLK_TCK") or 100
    out = []
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/cmdline", "rb") as fh:
                argv = [a.decode("utf-8", "replace")
                        for a in fh.read().split(b"\0") if a]
        except OSError:
            continue
        if not argv or not any(m in a for a in argv for m in WORKER_MODULES):
            continue
        if not argv[-1].isdigit():
            continue
        try:
            with open(f"/proc/{d}/stat", "rb") as fh:
                stat = fh.read().decode("utf-8", "replace")
            fields = stat[stat.rindex(")") + 2:].split()
            age = int(max(0.0, uptime - float(fields[19]) / hz))
        except (OSError, ValueError, IndexError):
            continue
        out.append((int(d), int(argv[-1]), age))
    return out


def _verify_target(pid: int, task_number: int) -> bool:
    """Re-read /proc at signal time. Guards against the pid having been
    recycled between the scan and the kill."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            argv = [a.decode("utf-8", "replace")
                    for a in fh.read().split(b"\0") if a]
    except OSError:
        return False
    return bool(argv) and any(m in a for a in argv for m in WORKER_MODULES) \
        and argv[-1] == str(task_number)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("task_number", nargs="?", type=int)
    ap.add_argument("--scan", action="store_true",
                    help="report tasks with duplicate workers, change nothing")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--all-for-task", action="store_true",
                    help="also kill the newest (task will be re-dispatched)")
    ap.add_argument("--grace", type=float, default=8.0)
    a = ap.parse_args(argv)

    procs = _procs()
    if procs is None:
        print("procfs unreadable — refusing to act", file=sys.stderr)
        return 2

    by_task: dict[int, list] = {}
    for pid, tn, age in procs:
        by_task.setdefault(tn, []).append((pid, age))

    if a.scan or a.task_number is None:
        dupes = {t: v for t, v in by_task.items() if len(v) > 1}
        if not by_task:
            print("no neo_worker processes running")
        for t, v in sorted(by_task.items()):
            flag = "  <-- DUPLICATES" if len(v) > 1 else ""
            ages = ", ".join(f"pid={p} age={g}s" for p, g in sorted(v, key=lambda x: -x[1]))
            print(f"task {t}: {len(v)} worker(s) [{ages}]{flag}")
        if a.task_number is None:
            print(f"\n{len(dupes)} task(s) with duplicates"
                  + (f": {sorted(dupes)}" if dupes else ""))
            return 0

    workers = sorted(by_task.get(a.task_number, []), key=lambda x: -x[1])
    if not workers:
        print(f"task {a.task_number}: no workers running — nothing to do")
        return 0
    if len(workers) == 1 and not a.all_for_task:
        print(f"task {a.task_number}: exactly one worker "
              f"(pid={workers[0][0]} age={workers[0][1]}s) — nothing to do")
        return 0

    victims = workers if a.all_for_task else workers[:-1]
    keep = None if a.all_for_task else workers[-1]
    if keep:
        print(f"task {a.task_number}: keeping newest pid={keep[0]} age={keep[1]}s")
    for pid, age in victims:
        if a.dry_run:
            print(f"  DRY-RUN would SIGTERM pid={pid} age={age}s")
            continue
        if not _verify_target(pid, a.task_number):
            print(f"  skip pid={pid}: no longer a neo_worker {a.task_number}")
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            print(f"  SIGTERM pid={pid} age={age}s")
        except ProcessLookupError:
            print(f"  pid={pid} already gone")
        except PermissionError:
            print(f"  pid={pid}: permission denied", file=sys.stderr)

    if a.dry_run:
        return 0
    time.sleep(a.grace)
    for pid, age in victims:
        if _verify_target(pid, a.task_number):
            try:
                os.kill(pid, signal.SIGKILL)
                print(f"  SIGKILL pid={pid} (ignored SIGTERM)")
            except (ProcessLookupError, PermissionError):
                pass

    left = len(_procs_for(a.task_number))
    print(f"task {a.task_number}: {left} worker(s) remaining")
    return 0


def _procs_for(task_number: int):
    return [(p, g) for p, t, g in (_procs() or []) if t == task_number]


if __name__ == "__main__":
    sys.exit(main())
