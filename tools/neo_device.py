#!/usr/bin/env python3
"""``neo device`` — see and recover the requester's OWN desktop devices.

A Mac mini's bridge Chrome crash-looped for 17 hours
while the app beat in, and nothing but a person at the Mac could fix it. These
commands queue a recovery on the device's next heartbeat (~30s), as the
turn's requester (loopback API + NEO_TURN_TOKEN, owner-scoped server-side).

    neo device list
    neo device restart-browser <device>     kill + relaunch the bridge Chrome
    neo device reset-profile <device> [--full]
        clear locks + move crash-prone state aside (keeps sign-ins);
        --full starts a fresh profile (old one kept; signs sites out)
    neo device relaunch <device>            quit + relaunch the whole app
    neo device update <device> [--force]    install the published build;
                                            --force relaunches even if current
    neo device clean-signin <device> --url <url> [--minutes N]
        close the automated bridge Chrome and open the SAME profile as a plain
        window at <url> with NO automation attached (Google refuses sign-in
        under automation). The bridge comes back when the person quits that
        Chrome, after N minutes (default 20, max 60), or on end-clean-signin.
        Needs app 0.9.3+.
    neo device end-clean-signin <device>    close that window now

<device> is a label (as shown in `list`) or a device_id. Recovery commands
need app 0.8.8+; an older app answers app_too_old: send `update` first (a
newer build installs and relaunches on any version).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request


def _base() -> str:
    return f"http://127.0.0.1:{os.environ.get('VULCAN_PORT') or '8443'}"


def call(method: str, path: str, body: dict | None = None) -> tuple[int, object]:
    token = (os.environ.get("NEO_TURN_TOKEN") or "").strip()
    data = json.dumps(body).encode() if body is not None else (b"" if method == "POST" else None)
    req = urllib.request.Request(_base() + path, method=method, data=data)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("X-Neo-Turn-Token", token)
    try:
        with urllib.request.urlopen(req, timeout=45) as r:  # noqa: S310 — loopback only
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except ValueError:
            return e.code, {"error": f"http {e.code}"}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return 0, {"error": f"neo api unreachable: {e}"}


def emit(status: int, body: object) -> int:
    print(json.dumps(body, indent=1, ensure_ascii=False))
    if status == 401:
        sys.stderr.write("not signed in: this needs the turn's NEO_TURN_TOKEN\n")
    return 0 if 200 <= status < 300 else 1


_LIST_KEYS = ("device_id", "label", "version", "platform", "online", "bridge_ready",
              "bridge_running", "bridge_error", "bridge_recovery", "bridge_clean_signin",
              "commands_supported", "clean_signin_supported", "command_pending", "command_result",
              "update_available", "latest_version", "seconds_ago", "owned")


def _dev(ref: str) -> str:
    return urllib.parse.quote(ref, safe="")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="neo device",
                                description="See and recover your own desktop devices.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="your devices with bridge + recovery state")
    for name, hlp in (("restart-browser", "kill + relaunch the bridge Chrome"),
                      ("relaunch", "quit + relaunch the whole app")):
        s = sub.add_parser(name, help=hlp)
        s.add_argument("device")
    r = sub.add_parser("reset-profile", help="clear locks + crash-prone browser state, relaunch")
    r.add_argument("device")
    r.add_argument("--full", action="store_true",
                   help="fresh profile instead (old one kept; signs sites out)")
    c = sub.add_parser("clean-signin",
                       help="open the bridge profile with NO automation, for a person to sign in")
    c.add_argument("device")
    c.add_argument("--url", required=True, help="page to open, e.g. https://accounts.google.com/")
    c.add_argument("--minutes", type=int, default=None,
                   help="close it after N minutes at the latest (default 20, max 60)")
    e = sub.add_parser("end-clean-signin", help="close the clean sign-in window, restart the bridge")
    e.add_argument("device")
    u = sub.add_parser("update", help="install the published build now")
    u.add_argument("device")
    u.add_argument("--force", action="store_true",
                   help="relaunch even if already current (app 0.8.8+)")
    a = p.parse_args(argv)
    if a.cmd == "list":
        st, body = call("GET", "/api/desktop/status")
        if isinstance(body, dict) and isinstance(body.get("devices"), list):
            body = {"ok": body.get("ok"), "devices": [
                {k: d.get(k) for k in _LIST_KEYS} for d in body["devices"]]}
        return emit(st, body)
    if a.cmd == "update":
        return emit(*call("POST", f"/api/desktop/devices/{_dev(a.device)}/update",
                          {"force": bool(a.force)}))
    cmd = {"restart-browser": "restart_browser", "relaunch": "relaunch_app",
           "reset-profile": "reset_browser_profile",
           "clean-signin": "clean_signin",
           "end-clean-signin": "end_clean_signin"}[a.cmd]
    payload: dict = {"cmd": cmd}
    if cmd == "reset_browser_profile" and a.full:
        payload["args"] = {"full": True}
    if cmd == "clean_signin":
        payload["args"] = {"url": a.url}
        if a.minutes is not None:
            payload["args"]["timeout_mins"] = a.minutes
    return emit(*call("POST", f"/api/desktop/devices/{_dev(a.device)}/command", payload))


if __name__ == "__main__":
    sys.exit(main())
