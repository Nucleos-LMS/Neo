#!/usr/bin/env python3
"""``neo vm`` — the requester's HOME VM from a shell, like ``neo pane``.

The home VM is a Linux VM on the requester's own Mac with an ordinary
Chromium in it: no debugging connection, the home network, and input sent as
mouse and keyboard events. USE IT WHEN A SITE DOES NOT WORK IN THE PANE OR
THE TEST CHROME: Google's "This browser or app may not be secure", a "verify
you are human" page that keeps coming back, a site that refuses
automation-attached browsers. Everything else stays on ``neo pane``.

Each thread works in its OWN tab (a browser window with an id): open one with
``new-tab``, and every step goes to that tab, never another thread's page.
Whole-screen work (a sign-in, a long key sequence) takes the EXCLUSIVE lease
first; other threads then wait and see "in use by task N".

Subcommands (each prints one JSON object; never image bytes or typed text):

  status                       the VM this thread uses, its lease, queue, my tabs
  leases                       every VM of yours: holder, queue, session health
  ensure                       start the VM if it is stopped (boots in ~1 min)
  tabs                         every window on the VM and which task owns it
  new-tab URL [--profile P]    open URL in a NEW window owned by this thread, in
                               Chromium profile P (its own cookie jar). Default:
                               the shared "scratch" profile. A named profile
                               (an app's, or "default" = the VM's original) is
                               reached only by naming it. A Google sign-in in
                               a profile an app record owns is refused (409).
  switch TAB | close TAB       bring forward / close one of THIS thread's tabs
  screenshot [--out FILE]      writes a JPEG of this thread's tab, prints its path
  goto URL                     navigate this thread's tab
  click X Y [--double|--right] [--mods ctrl+shift]   screen coords on 1440x900
  type TEXT | key KEY [KEY...] | scroll up|down [N] | move X Y | drag X1 Y1 X2 Y2
  lease [--why W] [--ttl S] [--wait S]   exclusive use; busy -> who holds it
  unlease                      give it back (always, when done)
  reap [--dry-run]             close stale windows now: tasks with no VM step for
                               $NEO_VM_TAB_IDLE_HOURS (2h), then the oldest idle
                               until $NEO_VM_MAX_WINDOWS (8) remain; never a task
                               that holds/waits for the lease or stepped <10 min ago
  resize                       restart the VM at its Mac's size (half the RAM,
                               4-8 GiB; half the cores, 2-4). Closes every window;
                               refused while other tasks use the VM. A stopped VM
                               is resized on its next start anyway.
  pilot GOAL [--url URL]       computer-use run in this thread's tab, ALWAYS
                               background: takes the lease, wakes the thread
  handoff ASK [--url U] [--site S]   a step needs the person (password, 2SV,
                               captcha): posts the pane card for this VM tab
                               into the thread and notifies them
  vault-fill ENTRY [--field both|username|password] [--x X --y Y]
                               fill a vault login into THIS thread's tab,
                               server-side: the secret never reaches this shell
                               (not argv, not output; never `neo vm type` a
                               password). Click the field first (neo vm click
                               X Y): the fill reads the tab's real address,
                               refuses unless it is on one of the entry's
                               sites (403 site_mismatch), clicks the field
                               again (--x/--y, default: where the pointer is)
                               and types. both = username, Tab, password.
                               Your own or shared entries only (neo pane
                               vault-list). Prints {ok, filled: [fields]}.
  vault-otp ENTRY [--x X --y Y]  the entry's current TOTP code, same rules

Common: --task N (default $NEO_TASK_NUMBER or the job credential's task),
--tab ID, --device ID|LABEL (default: the VM that last worked),
--profile NAME (new-tab / pilot --url: which Chromium profile; tabs carry it),
--timeout SECS (max 40; the shell cap is 45).
status / leases read the guest's memory used/total and window count
(WARNING over 85%).
status / leases add "summary": readable lines naming the holder (task N, or
connection <slug> for task N), each queue entry (position, kind, slug, task,
why, since) and each connection's session health (last_good, needs_signin,
detail); --text prints only those lines.
HANGS: every step has a hard deadline (~15s; typing scales with
length). A step that misses it answers {"ok": false, "stall": true, ...} naming
the stall instead of hanging; while it stays stuck the next step is refused at
once. After 2 stalls (or one step blocked 45s) the VM recovers by itself,
least disruptive first (input agent, then display+browser, then the VM; at most
once per 5 min) and a line lands in the lease holder's thread. A screenshot of
your tab that shows a crashed tab ("Aw, Snap!") reloads it ("recovered").
Exit 0 = ok, 1 = refused/failed (the JSON says why, e.g. "in use by task 12").
"""
from __future__ import annotations

import argparse
import base64
import json
import sys
import time
from pathlib import Path
from urllib.parse import quote

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

STEP_MAX_S = 40.0
STEP_DEFAULT_S = 35.0


def _call(method: str, path: str, payload: dict | None = None, *, timeout: float) -> dict:
    from neo.domain import social_browser
    return social_browser._pane_call(method, path, payload, timeout=timeout)  # noqa: SLF001


def _pane():
    """tools/neo_pane.py (not a package): its task default and output scrub."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("_neo_pane", Path(__file__).with_name("neo_pane.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def default_task() -> int | None:
    return _pane().default_task()


def scrub(out):
    return _pane().scrub(out)


def _q(device: str | None) -> str:
    return f"?device={quote(device)}" if device else ""


def _ts(v) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(float(v))) if v else "-"
    except (TypeError, ValueError):
        return str(v)


def _who(e: dict) -> str:
    """"task 12" / "connection google_photos for task 12" / "the pane"."""
    kind = e.get("kind") or "task"
    if kind == "connection":
        return f"connection {e.get('slug')}" + (f" for task {e['task']}" if e.get("task") else "")
    if kind == "pane":
        return "the pane"
    return f"task {e.get('task')}"


def vm_lines(vm: dict) -> list[str]:
    """Holder, queue and session health of one VM (vm_lease.public shape)."""
    name = vm.get("label") or vm.get("device_id")
    head = f"VM {name}" + (f" ({vm['device_id']})" if vm.get("label") and vm.get("device_id") else "")
    lines = [head + ":"]
    lease = vm.get("lease")
    if lease:
        why = f" ({lease['why']})" if lease.get("why") else ""
        extra = "".join([f", ends in {int(lease['expires_in'])}s" if lease.get("expires_in") is not None else "",
                         ", yours" if lease.get("yours") else "",
                         ", asked to yield" if lease.get("yield_asked") else ""])
        lines.append(f"  holder: {_who(lease)}{why}, since {_ts(lease.get('since'))}{extra}")
    else:
        lines.append("  holder: free")
    q = vm.get("queue") or []
    lines.append(f"  queue: {len(q)} waiting" if q else "  queue: empty")
    for i, w in enumerate(q, 1):
        lines.append(f"    #{w.get('position') or i} kind={w.get('kind') or 'task'} "
                     f"slug={w.get('slug') or '-'} task={w.get('task') if w.get('task') is not None else '-'} "
                     f"why={w.get('why') or '-'} since={_ts(w.get('since'))}")
    for r in vm.get("sessions") or []:
        prof = f" [profile {r['profile']}]" if r.get("profile") else ""
        state = "NEEDS SIGN-IN" if r.get("needs_signin") else "ok"
        lines.append(f"  session {r.get('slug')}{prof}: {state}, last_good={_ts(r.get('last_good'))}"
                     + (f", detail={r['detail']}" if r.get("detail") else ""))
    lines.extend(resource_lines(vm.get("resources")))
    return lines


def resource_lines(res: dict | None) -> list[str]:
    """Guest memory and windows."""
    if not res:
        return []
    g = res.get("guest") or {}
    own = f"{res.get('owned_windows', 0)} owned by tasks, cap {res.get('max_windows')}"
    if g.get("mem_total_mb"):
        out = [f"  guest: memory {g['mem_used_mb']}/{g['mem_total_mb']} MB ({g['mem_pct']}%), "
               f"{g.get('windows')} windows ({own}), swap {g.get('swap_used_mb', 0)} MB, "
               f"{g.get('cpus')} cpus, load {g.get('load')}"]
    else:
        out = [f"  guest: memory unknown{' (' + g['error'] + ')' if g.get('error') else ''}; "
               f"windows {own}"]
    if res.get("warning"):
        out.append(f"  WARNING: {res['warning']}")
    return out


def summary(op: str, out) -> list[str] | None:
    if not isinstance(out, dict) or out.get("ok") is False or out.get("error"):
        return None
    if op == "status":
        return vm_lines(out)
    if op == "leases":
        return [ln for vm in out.get("vms") or [] for ln in vm_lines(vm)] or ["no home VM"]
    return None


def do(a) -> dict:
    t = max(5.0, min(float(a.timeout or STEP_DEFAULT_S), STEP_MAX_S))
    op = a.op
    if op == "leases":
        return _call("GET", "/api/vm/leases?health=1", timeout=min(t + 5, STEP_MAX_S))
    base = f"/api/vm/{int(a.task)}"
    dev = {"device": a.device} if a.device else {}
    if op == "status":
        q = _q(a.device)
        return _call("GET", base + q + ("&" if q else "?") + "health=1",
                     timeout=min(t + 5, STEP_MAX_S))
    if op == "reap":
        return _call("POST", base + "/reap", {"dry_run": bool(a.dry_run), **dev}, timeout=t)
    if op == "resize":
        return _call("POST", base + "/resize", dev, timeout=STEP_MAX_S)
    if op == "ensure":
        return _call("POST", base + "/ensure", dev, timeout=t)
    if op == "tabs":
        return _call("GET", base + "/tabs" + _q(a.device), timeout=t)
    if op == "new-tab":
        body = {"url": a.url, **dev}
        if a.profile:
            body["profile"] = a.profile
        return _call("POST", base + "/tabs", body, timeout=t)
    if op == "switch":
        return _call("POST", f"{base}/tabs/{quote(a.target)}/switch", dev, timeout=t)
    if op == "close":
        return _call("DELETE", f"{base}/tabs/{quote(a.target)}" + _q(a.device), timeout=t)
    if op == "lease":
        return _call("POST", base + "/lease",
                     {"why": a.why or "", "ttl": a.ttl, "wait": min(a.wait, t - 3), **dev},
                     timeout=t)
    if op == "unlease":
        return _call("DELETE", base + "/lease" + _q(a.device), timeout=t)
    if op == "pilot":
        return _call("POST", base + "/pilot",
                     {"goal": a.goal, "url": a.url, "tab": a.tab,
                      **({"profile": a.profile} if a.profile else {}), **dev},
                     timeout=min(t, 30.0))
    if op == "handoff":
        return _call("POST", base + "/handoff",
                     {"ask": a.ask, "url": a.url, "site": a.site, "tab": a.tab, **dev},
                     timeout=t)
    if op in ("vault-fill", "vault-otp"):
        body = {"entry_id": a.entry, "field": "otp" if op == "vault-otp" else a.field,
                "tab": a.tab, **dev}
        if (a.x is None) != (a.y is None):
            return {"ok": False, "error": "--x and --y go together"}
        if a.x is not None:
            body.update(x=a.x, y=a.y)
        return _call("POST", base + "/vault", body, timeout=STEP_MAX_S)
    body: dict = {"tab": a.tab, **dev}
    if op == "screenshot":
        out = _call("POST", base + "/act", {"action": "screenshot", **body}, timeout=t)
        b64 = out.get("jpeg_b64") if isinstance(out, dict) else None
        if b64:
            path = Path(a.out or f"vm-{a.task}-{int(time.time())}.jpg").resolve()
            path.write_bytes(base64.b64decode(b64))
            out = dict(out, screenshot=str(path))
        return out
    if op == "goto":
        body.update(action="goto", url=a.url)
    elif op == "click":
        body.update(action="double_click" if a.double else "right_click" if a.right else "click",
                    x=a.x, y=a.y, mods=a.mods or "")
    elif op == "type":
        body.update(action="type", text=a.text)
    elif op == "key":
        body.update(action="key", keys=a.keys)
    elif op == "scroll":
        body.update(action="scroll", direction=a.direction, amount=a.amount)
    elif op == "move":
        body.update(action="move", x=a.x, y=a.y)
    elif op == "drag":
        body.update(action="drag", x1=a.x1, y1=a.y1, x2=a.x2, y2=a.y2)
    else:
        raise SystemExit(f"unknown op {op}")
    return _call("POST", base + "/act", body, timeout=t)


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="neo vm", description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__.split("\n\n", 1)[1])
    c = argparse.ArgumentParser(add_help=False)
    c.add_argument("--task", type=int, default=None)
    c.add_argument("--tab", default=None)
    c.add_argument("--device", default=None)
    c.add_argument("--timeout", type=float, default=None)
    c.add_argument("--profile", default=None)
    c.add_argument("--text", action="store_true",
                   help="status/leases: print the readable summary only")
    sub = ap.add_subparsers(dest="op", required=True)
    for n in ("status", "leases", "ensure", "tabs", "unlease", "resize"):
        sub.add_parser(n, parents=[c])
    sub.add_parser("reap", parents=[c]).add_argument("--dry-run", action="store_true")
    sub.add_parser("new-tab", parents=[c]).add_argument("url")
    sub.add_parser("switch", parents=[c]).add_argument("target")
    sub.add_parser("close", parents=[c]).add_argument("target")
    sub.add_parser("screenshot", parents=[c]).add_argument("--out", default=None)
    sub.add_parser("goto", parents=[c]).add_argument("url")
    p = sub.add_parser("click", parents=[c])
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p.add_argument("--double", action="store_true")
    p.add_argument("--right", action="store_true")
    p.add_argument("--mods", default=None)
    sub.add_parser("type", parents=[c]).add_argument("text")
    sub.add_parser("key", parents=[c]).add_argument("keys", nargs="+")
    p = sub.add_parser("scroll", parents=[c])
    p.add_argument("direction", choices=("up", "down"))
    p.add_argument("amount", type=int, nargs="?", default=3)
    p = sub.add_parser("move", parents=[c])
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p = sub.add_parser("drag", parents=[c])
    for k in ("x1", "y1", "x2", "y2"):
        p.add_argument(k, type=int)
    p = sub.add_parser("lease", parents=[c])
    p.add_argument("--why", default="")
    p.add_argument("--ttl", type=float, default=600)
    p.add_argument("--wait", type=float, default=0)
    p = sub.add_parser("pilot", parents=[c])
    p.add_argument("goal")
    p.add_argument("--url", default=None)
    p = sub.add_parser("vault-fill", parents=[c])
    p.add_argument("entry")
    p.add_argument("--field", choices=("both", "username", "password"), default="both")
    p.add_argument("--x", type=int, default=None)
    p.add_argument("--y", type=int, default=None)
    p = sub.add_parser("vault-otp", parents=[c])
    p.add_argument("entry")
    p.add_argument("--x", type=int, default=None)
    p.add_argument("--y", type=int, default=None)
    p = sub.add_parser("handoff", parents=[c])
    p.add_argument("ask")
    p.add_argument("--url", default=None)
    p.add_argument("--site", default=None)
    return ap


def main(argv=None) -> int:
    a = parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    if a.task is None and a.op != "leases":
        a.task = default_task()
    if a.task is None and a.op != "leases":
        print(json.dumps({"ok": False, "error": "no task: pass --task N "
                          "(or run inside a turn / detach job)"}))
        return 2
    out = do(a)
    lines = summary(a.op, out)
    if lines is not None and a.text:
        print("\n".join(lines))
    else:
        if lines is not None:
            out = dict(out, summary=lines)
        print(json.dumps(scrub(out), indent=2, default=str))
    ok = isinstance(out, dict) and out.get("ok", True) is not False and not out.get("error")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
