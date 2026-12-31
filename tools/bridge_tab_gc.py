#!/usr/bin/env python3
"""Garbage-collect leftover tabs on a paired device's bridge Chrome.

Automations now close their own tabs (BridgeSession tracks what a run opened
and finish()/close_bridge() sweep it), but tabs still strand when a run is
SIGKILLed, when Playwright is gone before the atexit backstop fires, or from
code that predates the fix. Left alone they pile up until the CDP WebSocket
wedges and the desktop auto-update defers forever (30 stale tabs,
94 targets: 17 on the owner's Mac).

This sweeper runs over Chrome's HTTP endpoints (/json/list + /json/close),
which work through the tunnel EVEN when the WebSocket is already wedged — so
it is also the recovery tool for that state.

Usage:
    python3 tools/bridge_tab_gc.py <requester-email>              # dry-run: list
    python3 tools/bridge_tab_gc.py <requester-email> --yes        # close them
    python3 tools/bridge_tab_gc.py <email> --keep example --yes  # spare matches

--keep is a case-insensitive substring matched against each tab's URL and
title; repeat it for several. Chrome's own pages (chrome://, devtools://) are
always spared. Default is a DRY RUN — nothing closes without --yes.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

if str(Path(__file__).resolve().parents[1]) not in sys.path:  # neo.* lives at the repo root
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ALWAYS_KEEP_PREFIXES = ("chrome://", "chrome-extension://", "devtools://")


def targets_to_close(tabs: list[dict], keep: list[str]) -> list[dict]:
    """The ``type == "page"`` targets the sweep should close: everything
    except Chrome's own surfaces and tabs matching a --keep substring."""
    keep_lc = [k.lower() for k in keep if k]
    out = []
    for t in tabs:
        if t.get("type") != "page":
            continue
        url = str(t.get("url") or "")
        title = str(t.get("title") or "")
        if url.startswith(ALWAYS_KEEP_PREFIXES):
            continue
        hay = (url + " " + title).lower()
        if any(k in hay for k in keep_lc):
            continue
        out.append(t)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("requester", help="email whose paired device to sweep")
    ap.add_argument("--keep", action="append", default=[],
                    help="spare tabs whose URL/title contains this substring "
                         "(case-insensitive; repeatable)")
    ap.add_argument("--yes", action="store_true",
                    help="actually close; without it this is a dry run")
    a = ap.parse_args()

    from neo.core import devices  # noqa: PLC0415 — after sys.path insert

    rt = devices.runtime_for(a.requester)
    if not rt or not rt.get("cdp_url"):
        print(f"no reachable bridge for {a.requester} "
              f"(runtime: {json.dumps(rt) if rt else None})")
        return 2
    base = str(rt["cdp_url"]).rstrip("/")
    # The desktop app's CDP gate wants its bearer token (never printed).
    auth = devices.cdp_headers(rt["cdp_url"], rt.get("device_id"))

    def http(path: str):
        req = urllib.request.Request(base + path,
                                     headers={"User-Agent": "echo-tab-gc", **auth})
        with urllib.request.urlopen(req, timeout=15) as r:
            body = r.read()
        return json.loads(body) if path == "/json/list" else body

    tabs = http("/json/list")
    doomed = targets_to_close(tabs, a.keep)
    pages = sum(1 for t in tabs if t.get("type") == "page")
    print(f"{pages} page tab(s) open; {len(doomed)} to close"
          f"{'' if a.yes else ' (dry run — pass --yes to close)'}")
    closed = 0
    for t in doomed:
        line = f"  - {(t.get('title') or '')[:60]} | {(t.get('url') or '')[:90]}"
        if not a.yes:
            print(line)
            continue
        try:
            http("/json/close/" + t["id"])
            closed += 1
            print("closed" + line[1:])
        except Exception as e:  # noqa: BLE001
            print(f"FAILED{line[1:]} ({e})")
    if a.yes:
        remaining = sum(1 for t in http("/json/list")
                        if t.get("type") == "page")
        print(f"closed {closed}; {remaining} page tab(s) remain")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
