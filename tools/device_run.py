#!/usr/bin/env python3
"""Run a shell command on one of the requester's OWN paired devices.

    python3 tools/device_run.py list
    python3 tools/device_run.py run "Mac mini" -- 'cd ~/neo-mobile && npx cap sync ios'
    python3 tools/device_run.py run <device_id> --timeout 1800 --task 12 -- xcodebuild ...
    python3 tools/device_run.py show <device> <cmd_id>

Works inside a turn: authenticates over loopback with the turn's
X-Neo-Turn-Token, so it can only reach devices the turn's REQUESTER owns
with "Terminal" turned on (Settings → My devices). Exit status is the remote
command's exit code (124 = still running when --wait ran out, 3 = refused).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request


def _env_get(name, default=None, environ=None):
    """NEO_<x> first, legacy ECHO_<x> second (stdlib copy of neo.core.config.env_get)."""
    e = os.environ if environ is None else environ
    b = name[4:] if name.startswith("NEO_") else name[5:] if name.startswith("ECHO_") else name
    return e["NEO_" + b] if "NEO_" + b in e else e.get("ECHO_" + b, default)

BASE = f"http://127.0.0.1:{os.environ.get('VULCAN_PORT', '8443')}"


def _call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    tok = os.environ.get("NEO_TURN_TOKEN", "")
    if not tok:
        sys.exit("NEO_TURN_TOKEN is not set — run this from inside a Neo turn")
    req = urllib.request.Request(
        BASE + path, method=method,
        data=(json.dumps(body).encode() if body is not None else None),
        headers={"X-Neo-Turn-Token": tok, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {"error": f"HTTP {e.code}"}


def _devices() -> list[dict]:
    code, data = _call("GET", "/api/devices")
    if code != 200:
        sys.exit(f"device list failed: HTTP {code} {data}")
    return data.get("devices") or []


def _resolve(ref: str) -> dict:
    devs = [d for d in _devices() if d.get("owned")]
    exact = [d for d in devs if ref in (d["device_id"], d.get("label"))]
    if len(exact) == 1:
        return exact[0]
    part = [d for d in devs if ref.lower() in (d.get("label") or "").lower()]
    if len(part) == 1:
        return part[0]
    names = ", ".join(f"{d.get('label')} ({d['device_id']})" for d in devs) or "none"
    sys.exit(f"no single owned device matches {ref!r}; yours: {names}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="op", required=True)
    sub.add_parser("list")
    r = sub.add_parser("run")
    r.add_argument("device")
    r.add_argument("--cwd")
    r.add_argument("--timeout", type=int, default=600, help="seconds the command may run")
    r.add_argument("--wait", type=int, default=None,
                   help="seconds to wait here for it (default: --timeout + 60)")
    r.add_argument("--task", type=int, default=None)
    r.add_argument("--admin", action="store_true", help="allow sudo (needs Administrator on)")
    r.add_argument("command", nargs=argparse.REMAINDER)
    s = sub.add_parser("show")
    s.add_argument("device")
    s.add_argument("cmd_id")
    a = ap.parse_args()

    if a.op == "list":
        for d in _devices():
            p = d.get("permissions") or {}
            on = ",".join(k for k, v in p.items() if v) or "-"
            print(f"{d['device_id']}  {d.get('label')!s:28} "
                  f"{'online ' if d.get('online') else 'offline'} "
                  f"{'owned' if d.get('owned') else 'shared'}  perms={on}")
        return 0

    dev = _resolve(a.device)
    if a.op == "show":
        code, data = _call("GET", f"/api/devices/{dev['device_id']}/commands/{a.cmd_id}")
        print(json.dumps(data, indent=2))
        return 0 if code == 200 else 1

    cmd = " ".join(a.command[1:] if a.command[:1] == ["--"] else a.command).strip()
    if not cmd:
        sys.exit("no command given (put it after --)")
    task = a.task or (int(_env_get("NEO_TASK_NUMBER"))
                      if (_env_get("NEO_TASK_NUMBER") or "").isdigit() else None)
    code, data = _call("POST", f"/api/devices/{dev['device_id']}/commands",
                       {"command": cmd, "cwd": a.cwd, "timeout_secs": a.timeout,
                        "as_admin": a.admin, "task_number": task})
    if code == 202 and data.get("needs_yes"):
        # The person sees the exact command; their yes queues it.
        import sys as _s
        from pathlib import Path
        _s.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from neo.core import turn_send
        print("waiting for the person's yes to this command", file=sys.stderr)
        v = turn_send.status(data["id"], wait=25)
        if v.get("status") != "sent":
            print(f"NOT RUN YET: {v.get('message') or v.get('error')} "
                  f"(see it later with: device_run.py show {dev['device_id']} <id>)", file=sys.stderr)
            return 3
        code, data = v["result"]["http"], v["result"]["body"]
    if code != 200:
        print(f"REFUSED: {data.get('error') or data}", file=sys.stderr)
        return 3
    cid = data["command"]["id"]
    print(f"[{dev.get('label')}] queued {cid}", file=sys.stderr)
    deadline = time.time() + (a.wait if a.wait is not None else a.timeout + 60)
    shown = 0
    while True:
        _, data = _call("GET", f"/api/devices/{dev['device_id']}/commands/{cid}")
        row = data.get("command") or {}
        out = row.get("output") or ""
        if len(out) > shown:
            sys.stdout.write(out[shown:])
            sys.stdout.flush()
            shown = len(out)
        st = row.get("status")
        if st in ("done", "failed", "refused", "expired"):
            if row.get("error"):
                print(f"\n[{st}] {row['error']}", file=sys.stderr)
            if st in ("refused", "expired"):
                return 3
            return int(row.get("exit_code") if row.get("exit_code") is not None else 1)
        if time.time() > deadline:
            print(f"\n[still {st}] check later: device_run.py show "
                  f"{dev['device_id']} {cid}", file=sys.stderr)
            return 124
        time.sleep(2)


if __name__ == "__main__":
    sys.exit(main())
