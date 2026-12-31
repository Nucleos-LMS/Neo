#!/usr/bin/env python3
"""``neo bot`` — act on a bot from a turn, as a CLI.

    neo bot new-thread <slug>    switch the bot to a fresh main chat thread

The old main thread stays as an ordinary task with its history; the bot's
charter, rhythms, rounds and team are unchanged. Calls the same loopback API
route the app uses, signed in as the turn's requester (X-Neo-Turn-Token), so
it can only touch the requester's own bots. Prints one JSON value.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request


def _neo_env(base: str, default: str = "") -> str:
    """NEO_<base>, else the legacy ECHO_<base>, else ``default`` (stdlib-only:
    this file runs by path, without the neo package)."""
    for prefix in ("NEO_", "ECHO_"):
        v = os.environ.get(prefix + base)
        if v:
            return v
    return default


def _env(name: str, default: str = "") -> str:
    b = name[4:]
    return _neo_env(b, default)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="neo bot", description="Act on one of your bots.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("new-thread", help="switch a bot to a fresh main chat thread")
    s.add_argument("slug")
    a = ap.parse_args(argv)
    tok = _env("NEO_TURN_TOKEN")
    if not tok:
        print(json.dumps({"error": "no turn token: run this inside a Neo turn"}))
        return 2
    port = _env("NEO_PORT") or os.environ.get("VULCAN_PORT") or "8443"
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/bots/{a.slug}/new-thread", data=b"{}",
        method="POST", headers={"X-Neo-Turn-Token": tok, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        print(json.dumps({"error": f"HTTP {e.code}", "detail": e.read().decode()[:300]}))
        return 1
    bot = body.get("bot") or {}
    print(json.dumps({"ok": True, "slug": a.slug, "home_task": bot.get("home_task")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
