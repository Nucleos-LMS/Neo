#!/usr/bin/env python3
"""``neo calendar`` — the requester's OWN calendar, from inside any turn.

Turn side of the calendar broker. Same contract as
``neo mail``: loopback API + the turn's NEO_TURN_TOKEN; the server resolves the
requester's OWN connected calendar (Microsoft 365, Google, or any app that
declares ``calendar:<protocol>``). No credentials here, no neo.* imports.

    neo calendar accounts
    neo calendar events --start 2026-12-04T00:00:00 --end 2026-12-11T00:00:00
                        [--tz America/Los_Angeles] [--account KEY]

A naive --start/--end is wall-clock in --tz. Quote each event's
``local_label`` verbatim; never derive a weekday yourself. Window <= 62 days.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from neo_mail import call, emit  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="neo calendar",
                                description="Your OWN calendar, via Neo's loopback broker.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("accounts", help="your connected calendars")
    e = sub.add_parser("events", help="your own events in a window")
    e.add_argument("--start", required=True)
    e.add_argument("--end", required=True)
    e.add_argument("--tz", default="America/Los_Angeles")
    e.add_argument("--account", default="")
    a = p.parse_args(argv)
    if a.cmd == "accounts":
        return emit(*call("GET", "/api/calendar/accounts"))
    return emit(*call("GET", "/api/calendar", {"start": a.start, "end": a.end,
                                                "tz": a.tz, "account": a.account}))


if __name__ == "__main__":
    sys.exit(main())
