#!/usr/bin/env python3
"""``neo remind`` — reminders and timers from a turn, as a CLI.

Replaces the python heredoc the REMINDERS policy used to paste into every
prompt (``cd <<REPO>> && <<PY>> - <<'PY' ...``). Same
engine, same scoping: the store is this turn's own (``neo_turn_store``),
the person is the turn's requester (never typed), and ``neo.core.reminders``
owns the zone math and recurrence.

    neo remind set --text "Call the front desk, 555-0100" \\
        --at 2026-09-25T11:00:00 [--tz Asia/Tokyo] [--repeat weekdays] \\
        [--task N] [--audience agent]
    neo remind list [--limit 50]
    neo remind cancel <id>

``--at`` is a NAIVE local wall clock (no offset); the zone defaults to the
requester's own. ``--task`` defaults to the turn's own task (NEO_TASK_NUMBER, legacy ECHO_TASK_NUMBER,
then the token's task) so the reminder posts into THIS thread. Each command
prints one JSON value.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
for _p in (str(REPO), str(REPO / "tools")):
    if _p not in sys.path:
        sys.path.append(_p)


def _env_get(name, default=None, environ=None):
    """NEO_<x> first, legacy ECHO_<x> second (stdlib copy of neo.core.config.env_get)."""
    e = os.environ if environ is None else environ
    b = name[4:] if name.startswith("NEO_") else name[5:] if name.startswith("ECHO_") else name
    return e["NEO_" + b] if "NEO_" + b in e else e.get("ECHO_" + b, default)


def _default_task(p: dict) -> int | None:
    raw = (_env_get("NEO_TASK_NUMBER") or "").strip()
    if raw.isdigit():
        return int(raw)
    t = p.get("task_number")
    return int(t) if t is not None else None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="neo remind",
                                 description="Reminders and timers for this turn's requester.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("set", help="create a reminder")
    s.add_argument("--text", required=True)
    s.add_argument("--at", dest="when_local", required=True,
                   help="naive local wall clock, YYYY-MM-DDTHH:MM:00 (no offset)")
    s.add_argument("--tz", default=None, help="only when the person named a zone")
    s.add_argument("--repeat", default=None,
                   help="daily|weekdays|weekly|monthly|yearly|every:<N><m|h|d|w>")
    s.add_argument("--task", type=int, default=None,
                   help="thread to post into (default: this turn's task)")
    s.add_argument("--audience", choices=("user", "agent"), default="user")
    ls = sub.add_parser("list", help="this person's live reminders")
    ls.add_argument("--limit", type=int, default=50)
    c = sub.add_parser("cancel", help="cancel one reminder")
    c.add_argument("id", type=int)
    a = ap.parse_args(argv)

    from neo_turn_store import NotATurn, principal, turn_store  # noqa: E402
    from neo.core import reminders  # noqa: E402
    try:
        p = principal()
    except NotATurn as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    who = p.get("requester")
    if not who:
        print("REFUSED: this turn has no requester to remind", file=sys.stderr)
        return 2
    s_ = turn_store()
    if a.cmd == "set":
        task = a.task if a.task is not None else _default_task(p)
        out = reminders.schedule(s_, user_email=who, text=a.text,
                                 when_local=a.when_local, tz=a.tz, repeat=a.repeat,
                                 task_number=task, audience=a.audience)
    elif a.cmd == "list":
        out = reminders.upcoming(s_, who, limit=a.limit)
    else:
        out = {"cancelled": bool(reminders.cancel(s_, a.id, user_email=who)), "id": a.id}
    print(json.dumps(out, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
