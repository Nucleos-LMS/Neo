"""Register a wake on THIS task — "end my turn, re-enter the thread when the
detached work is done (or by the deadline, no matter what)."

Runs only inside a Neo turn: the turn's principal token names the requester
and the task; there is no flag to wake somebody else's thread. One firing per
row — the woken turn registers the next wake itself. There is no limit on
how many wakes a task may fire.

    cd "$NEO_HOME" && .venv/bin/python tools/continuation.py \
        register --directive "wave 5 finished - post results, launch wave 6" \
        --deadline-secs 2400 [--wait-pid 12345] [--wait-file /abs/path/DONE]

    tools/continuation.py list
    tools/continuation.py cancel <id>

``--deadline-secs`` is the contract (60..86400): the wake fires by then even
if the watched PID/file never resolves. The PID/file watch only fires EARLIER.
From Python:

    from neo_turn_store import turn_store, principal
    from continuation import register
    row = register(turn_store(), principal(),
                   directive="...", deadline_secs=1800, wait_file="/abs/DONE")
"""
from __future__ import annotations

import argparse
import json
import sys

from neo_turn_store import NotATurn, principal, turn_store  # noqa: F401


def register(store, p: dict, *, directive: str, deadline_secs: int,
             wait_pid: int | None = None, wait_file: str | None = None) -> dict:
    """Register one wake on the turn's own task; returns the stored row."""
    if hasattr(store, "_call"):  # remote turn store — the server validates
        return store.create_continuation(
            directive=directive, deadline_secs=int(deadline_secs),
            wait_pid=wait_pid, wait_file=wait_file,
            task_number=p.get("task_number"))
    from neo.core import continuations as cont

    return cont.schedule(
        store, user_email=p["requester"], task_number=int(p["task_number"]),
        directive=directive, deadline_secs=int(deadline_secs),
        wait_pid=wait_pid, wait_file=wait_file, created_by=p.get("requester"))


def _list(store, p: dict) -> list[dict]:
    if hasattr(store, "_call"):
        return store.list_continuations()
    return store.list_continuations(
        user_email=p.get("requester"), task_number=p.get("task_number"),
        status="pending")


def _cancel(store, p: dict, cont_id: int) -> bool:
    if hasattr(store, "_call"):
        return store.cancel_continuation(int(cont_id))
    return store.cancel_continuation(int(cont_id), user_email=p.get("requester"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("register", help="register one wake on this task")
    r.add_argument("--directive", required=True,
                   help="what the woken turn should do, one short sentence")
    r.add_argument("--deadline-secs", type=int, required=True,
                   help="fire by now+N seconds no matter what (60..86400)")
    r.add_argument("--wait-pid", type=int, default=None,
                   help="fire early when this PID exits (advisory)")
    r.add_argument("--wait-file", default=None,
                   help="fire early when this absolute path appears (advisory)")
    sub.add_parser("list", help="pending wakes on this task")
    c = sub.add_parser("cancel", help="cancel a pending wake by id")
    c.add_argument("continuation_id", type=int)
    a = ap.parse_args(argv)
    try:
        p = principal()
        store = turn_store()
    except NotATurn as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    try:
        if a.cmd == "register":
            row = register(store, p, directive=a.directive,
                           deadline_secs=a.deadline_secs,
                           wait_pid=a.wait_pid, wait_file=a.wait_file)
            print(json.dumps(row, default=str))
            return 0
        if a.cmd == "list":
            for row in _list(store, p):
                print(json.dumps(row, default=str))
            return 0
        ok = _cancel(store, p, a.continuation_id)
        print(json.dumps({"canceled": bool(ok)}))
        return 0 if ok else 1
    except (PermissionError, ValueError) as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
