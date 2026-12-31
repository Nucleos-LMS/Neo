#!/usr/bin/env python3
"""Run an app's stored script from a turn — no code in the repo, no commit.

    python3 tools/app_run.py <slug> --task <N> [--param k=v ...] [--file NAME ...]

Calls the web app over loopback (it launches the sandbox; see app_runner).
The requester is whoever the task's current turn belongs to — this tool
cannot pick. The person is asked before the run, unless they gave this app a
standing approval; "pending" (exit 4) means they have not answered yet and
their yes still runs it, so do not start it again.
Prints the run's log and result, and emits any cards the
script proposed as [DRAFT_CARD: …] markers so the thread renders them with
their Send buttons — the human's tap performs the effect, never the script.

--file NAME hands the run one of THIS TASK's attachments, for an app holding
the `files` entitlement; the script reaches it as app.file("NAME") and feeds
it to any file input. Names only — never a path, so a run can only be given
files the human can already see in the thread.

Storing a script: python3 tools/app_run.py <slug> --set-script path.py --as you@… [--note …]
Entitlements:    python3 tools/app_run.py <slug> --permissions
                 python3 tools/app_run.py <slug> --grant device_browser --as you@…
                 (--grant is an OPERATOR-shell path: inside a turn it refuses,
                  because a grant is the owner's tap on /app/apps/<slug>/settings)
                 python3 tools/app_run.py <slug> --revoke files --as you@…

An app that uses a key which is not its own gets no key until a super admin
has checked where the app sends it, and says so (operator shell only, refused
in a turn; pinned to the app's settings as they are then):
                 python3 tools/app_run.py <slug> --approve-key --as you@…
                 python3 tools/app_run.py --waiting-keys       (which apps wait for that)

Which MACHINE it runs on (a browser_session app's session lives in one
Chrome profile, so this belongs on the record, not on each run):
    python3 tools/app_run.py <slug> --set-device "Mac mini" --as you@…
    python3 tools/app_run.py <slug> --set-device none --as you@…   # clear the pin
    python3 tools/app_run.py <slug> --devices                      # what you can pin to
    python3 tools/app_run.py <slug> --task N --device "Mac mini"   # override once
A pinned app that cannot reach its machine REFUSES and names it; it never
falls back to another box, because running it elsewhere gives a confidently
wrong "not signed in" rather than an error.

The app's UI (what opens when someone taps it — see neo/web/routes/app_ui.py):
    python3 tools/app_run.py <slug> --set-ui ./ui --as you@…    # a whole folder
    python3 tools/app_run.py <slug> --list-ui
    python3 tools/app_run.py <slug> --rm-ui old.js --as you@…
--set-ui uploads a DIRECTORY, keeping its layout, and needs an index.html in
it — that's the page a launch opens. It replaces the files it names and leaves
the rest alone, so a one-file fix is a one-file push; use --rm-ui to drop one.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def _env_get(name, default=None, environ=None):
    """NEO_<x> first, legacy ECHO_<x> second (stdlib copy of neo.core.config.env_get)."""
    e = os.environ if environ is None else environ
    b = name[4:] if name.startswith("NEO_") else name[5:] if name.startswith("ECHO_") else name
    return e["NEO_" + b] if "NEO_" + b in e else e.get("ECHO_" + b, default)

REPO = Path(__file__).resolve().parents[1]


# POST /api/org/apps/<slug>/permissions
# is a HUMAN-TAP route (neo/web/turn_auth.HUMAN_TAP_ROUTES): a turn token gets
# 403, because granting an app a capability widens what it can do and that yes
# is the owner's own tap. --grant used to write the same row straight into the
# database, so a turn (or an injection riding one) could skip the rule by
# taking the CLI instead of the route. A grant from a turn context is now
# refused here; an operator shell (no turn markers in the environment) keeps
# the documented `--grant <permission> --as <owner>` path unchanged.
# Revoking stays open: it can only stop an effect, never cause one.
#
# Markers every Neo turn, and every job detached from one, carries. Any one of
# them set (NEO_ or legacy ECHO_ prefix) means "a turn is driving this".
_TURN_MARKERS = ("TURN_TOKEN", "TASK_NUMBER", "REQUESTER", "SESSION_WORKER",
                 "TURN_STORE_URL", "JOB_TOKEN", "TURN_ACCEPTED_AT")


def turn_context(environ=None):
    """The first turn marker present in ``environ``, else None (operator shell)."""
    e = os.environ if environ is None else environ
    for base in _TURN_MARKERS:
        for name in ("NEO_" + base, "ECHO_" + base):
            if str(e.get(name) or "").strip():
                return name
    return None


def grant_refusal(slug: str, permission: str, marker: str) -> str:
    return (f"REFUSED: granting {permission!r} to {slug} is the owner's own tap, "
            f"and this is a turn ({marker} is set). Ask them to open "
            f"/app/apps/{slug}/settings and switch {permission} to Granted under "
            "Permissions. POST /api/org/apps/<slug>/permissions refuses a turn "
            "token for the same reason (human_tap_only); do not write the grant "
            "any other way.")


def _port() -> str:
    return os.environ.get("VULCAN_PORT") or "8443"


def _run_timeout() -> int:
    """A run with a standing approval happens inside the call: the script's own
    limit, and the wait for a pinned device (app_runner.device_browser)."""
    try:
        pin_wait = max(0, int(_env_get("NEO_PINNED_DEVICE_WAIT_SECS", "180") or "180"))
    except ValueError:
        pin_wait = 180
    return int(_env_get("NEO_APP_RUN_TIMEOUT", "600")) + 90 + pin_wait


def _host(method: str, path: str, body, timeout: int = 120) -> dict:
    """Neo's service, as this turn. ``body``: bytes as they are, else JSON."""
    raw = body if body is None or isinstance(body, bytes) else json.dumps(body).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{_port()}{path}", data=raw, method=method,
        headers={"Content-Type": "application/octet-stream" if isinstance(body, bytes)
                 else "application/json", "X-Neo-Turn-Token": _env_get("NEO_TURN_TOKEN", "") or ""})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            out = json.loads(e.read())
        except ValueError:
            out = {}
        return {"error": f"http_{e.code}", **(out if isinstance(out, dict) else {}), "ok": False}


def _wait(out: dict, seconds: float = 50) -> dict:
    """Give the person a moment to answer."""
    end = time.monotonic() + seconds
    while out.get("ok") and out.get("status") in ("pending", "sending") and time.monotonic() < end:
        out = {**out, **_host("POST", "/internal/turn/send-status", {
            "id": out["id"], "wait": min(25, max(0, end - time.monotonic()))})}
    return out


def _say_not_done(out: dict) -> int:
    status = out.get("status") or out.get("error") or "failed"
    text = out.get("message") or out.get("detail") or ""
    if status in ("pending", "sending"):
        text = (f"{text} Their yes still does it later: do NOT start it again. "
                f"Look with: --status {out.get('id')}")
    print(f"[app_run] {status}: {text}", file=sys.stderr)
    return 4 if status in ("pending", "sending") else 1


def _changed(slug: str) -> None:
    print(f"[app_run] {slug} was changed by a turn. Until a person approves it, a run shows them the "
          f"whole script, and its schedule and service stay off. To ask: tools/app_run.py {slug} "
          "--approve (add --standing to also run it later without asking)", file=sys.stderr)


def _change_from_turn(a) -> int:
    """A turn has no write access to the apps' own store: the service writes."""
    at = f"/api/apps/{urllib.parse.quote(a.slug, safe='')}"
    calls = []
    if a.set_script:
        calls.append(("PUT", f"{at}/automation", {"source": Path(a.set_script).read_text(),
                                                  "kind": a.kind, "note": a.note}))
    if a.set_ui:
        root = Path(a.set_ui).resolve()
        files = sorted(f for f in root.rglob("*") if f.is_file()) if root.is_dir() else []
        if not (root / "index.html").is_file():
            print("REFUSED: that folder has no index.html at its root", file=sys.stderr)
            return 3
        calls += [("PUT", f"{at}/ui/files/{urllib.parse.quote(f.relative_to(root).as_posix())}",
                   f.read_bytes()) for f in files]
    if a.rm_ui:
        calls.append(("DELETE", f"{at}/ui/files/{urllib.parse.quote(a.rm_ui)}", b""))
    code = _do(calls)
    if code == 0:
        _changed(a.slug)
    return code


def _no(out: dict) -> int:
    print(f"REFUSED: {out.get('error') or 'failed'}: {out.get('detail') or out.get('message') or ''}",
          file=sys.stderr)
    return 3


def _do(calls: list) -> int:
    """Make the changes. What other people can open waits for the person: 4 then."""
    asked, code = [], 0
    for method, path, body in calls:
        out = _host(method, path, body)
        if out.get("needs_yes"):
            asked.append({**out, "ok": True})
            continue
        if out.get("error"):
            return _no(out)
        out.pop("files", None)
        print(json.dumps(out))
    end = time.monotonic() + 50
    for out in asked:
        out = _wait(out, max(1, end - time.monotonic()))
        if out.get("ok") and out.get("status") == "sent":
            print(json.dumps(out.get("result"), default=str))
        else:
            code = max(code, _say_not_done(out))
    return code


def _settings_from_turn(a) -> int:
    """--devices, --set-device, --permissions, --revoke, --list-ui in a turn,
    which cannot open the apps' store: the same things through the service."""
    slug = urllib.parse.quote(a.slug, safe="")
    if a.set_device is not None or a.devices:
        if str(REPO) not in sys.path:  # neo.* lives at the repo root
            sys.path.insert(0, str(REPO))
        from neo.core.devices import match_device  # noqa: WPS433
        got = _host("GET", "/api/devices", None)
        if got.get("error"):
            return _no(got)
        if a.set_device is not None:
            ref, pin = a.set_device.strip(), None
            if ref.lower() not in ("none", "any", "clear", ""):
                d = match_device(got["devices"], ref)
                if d is None:
                    print(f"REFUSED: no device of yours matches {ref!r} — run --devices to see them",
                          file=sys.stderr)
                    return 3
                pin = d["device_id"]
            code = _do([("PATCH", f"/api/org/apps/{slug}", {"device": pin})])
            if code:
                return code
        apps = _host("GET", "/api/org/apps", None)
        if apps.get("error"):
            return _no(apps)
        spec = next((s for s in apps["apps"] if s.get("slug") == a.slug), None)
        if spec is None:
            print(f"no app {a.slug!r}", file=sys.stderr)
            return 2
        _print_devices(got["devices"], spec.get("device"))
        return 0
    if a.revoke:
        code = _do([("DELETE", f"/api/org/apps/{slug}/permissions/{urllib.parse.quote(a.revoke, safe='')}", {})])
        if code:
            return code
    if a.list_ui:
        out = _host("GET", f"/api/apps/{slug}/ui", None)
        if out.get("error"):
            return _no(out)
        _print_ui({"files": out["file_count"], **{k: out[k] for k in ("bytes", "entry", "version")}},
                  out["files"], out["versions"][:20])
        return 0
    out = _host("GET", f"/api/org/apps/{slug}/permissions", None)
    if out.get("error"):
        return _no(out)
    print(json.dumps(out["permissions"], indent=1))
    return 0


def _print_devices(devices: list, pinned) -> None:
    for d in devices:
        mark = "*" if d["device_id"] == pinned else " "
        state = ("ready" if d.get("bridge_ready")
                 else "online, no bridge" if d.get("online") else "offline")
        print(f" {mark} {d['device_id']}  {d.get('label') or '?':24} {state}")
    print(f"pinned to: {pinned or '(none — freshest live device)'}")


def _print_ui(summary: dict, files: list, versions=None) -> None:
    print(json.dumps({"summary": summary, "files": [f["path"] for f in files]}, indent=1))
    if versions is not None:
        print("history:")
        for v in versions:
            print(f"  v{v['version']:<4} {v['action']:<7} {v['path']}  by {v['updated_by']}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("slug", nargs="?")
    ap.add_argument("--task", type=int)
    ap.add_argument("--param", action="append", default=[], metavar="k=v")
    ap.add_argument("--device-host", default=None)
    ap.add_argument("--device", default=None, metavar="ID|LABEL",
                    help="run on this paired machine instead of the app's own")
    ap.add_argument("--set-device", default=None, metavar="ID|LABEL",
                    help="pin the app to this machine ('none' clears the pin)")
    ap.add_argument("--devices", action="store_true",
                    help="list the machines this app could be pinned to")
    ap.add_argument("--file", action="append", default=[], metavar="NAME",
                    help="hand the run one of this task's attachments (needs the 'files' permission)")
    ap.add_argument("--permissions", action="store_true",
                    help="show what this app asks for and what has been approved")
    ap.add_argument("--grant", metavar="PERMISSION")
    ap.add_argument("--revoke", metavar="PERMISSION")
    ap.add_argument("--approve-key", action="store_true",
                    help="with --as <super admin>: let this app use a key that is not its "
                         "own, as its record stands now")
    ap.add_argument("--waiting-keys", action="store_true",
                    help="list the apps that get no key until a super admin approves them")
    ap.add_argument("--set-script", metavar="FILE", help="store FILE as the app's script instead of running")
    ap.add_argument("--as", dest="actor", help="with --set-script: who is writing it (owner/super admin)")
    ap.add_argument("--kind", default="playwright-python")
    ap.add_argument("--note", default="")
    ap.add_argument("--set-ui", metavar="DIR",
                    help="upload DIR as the app's UI (needs index.html at its root)")
    ap.add_argument("--list-ui", action="store_true",
                    help="what UI files this app ships, and its change log")
    ap.add_argument("--rm-ui", metavar="PATH", help="delete one UI file")
    ap.add_argument("--approve", action="store_true",
                    help="ask the person to approve what turns changed on this app")
    ap.add_argument("--standing", action="store_true",
                    help="with --approve: also let Neo run it later without asking")
    ap.add_argument("--status", metavar="ID", help="what became of a run or approval that was pending")
    a = ap.parse_args(argv)

    if a.waiting_keys:
        if str(REPO) not in sys.path:
            sys.path.insert(0, str(REPO))
        from neo.domain import org_apps  # noqa: WPS433
        for row in org_apps.apps_awaiting_key_approval():
            print(f"{row['slug']}: {row['reason']}")
        return 0
    if not a.slug and not a.status:
        ap.error("the following arguments are required: slug")
    if a.approve or a.status:
        if a.status:
            out = _wait({"ok": True, "status": "pending", "id": a.status}, 1)
        else:
            out = _wait(_host("POST", "/internal/turn/send", {
                "path": "app.approve", "request": {"slug": a.slug, "standing": a.standing}}))
        if not out.get("ok") or out.get("status") != "sent":
            return _say_not_done(out)
        print(json.dumps(out.get("result"), default=str))
        return 0

    if turn_context() and (a.set_device is not None or a.devices or a.permissions or a.list_ui
                           or a.revoke) and not a.grant:
        return _settings_from_turn(a)
    if a.grant and turn_context():
        print(grant_refusal(a.slug, a.grant, turn_context()), file=sys.stderr)
        return 3

    if a.set_device is not None or a.devices:
        if str(REPO) not in sys.path:  # neo.* lives at the repo root
            sys.path.insert(0, str(REPO))
        from neo.core import devices as dv  # noqa: WPS433
        from neo.domain import org_apps  # noqa: WPS433
        spec = org_apps.get_spec(a.slug)
        if spec is None:
            print(f"no app {a.slug!r}", file=sys.stderr)
            return 2
        owner = org_apps._owner_of(a.slug)
        if a.set_device is not None:
            ref = a.set_device.strip()
            pin = None
            if ref and ref.lower() not in ("none", "any", "clear", ""):
                d = dv.find_device(a.actor or owner, ref)
                if d is None:
                    print(f"REFUSED: no device of yours matches {ref!r} — "
                          f"run --devices to see them", file=sys.stderr)
                    return 3
                pin = d["device_id"]
            try:
                org_apps.update_app(a.slug, {"device": pin}, actor=a.actor or "")
            except PermissionError:
                print(f"REFUSED: only {a.slug}'s owner can pin its device",
                      file=sys.stderr)
                return 3
            except ValueError as e:
                print(f"REFUSED: {e}", file=sys.stderr)
                return 3
            spec = org_apps.get_spec(a.slug) or {}
        pinned = (spec or {}).get("device")
        _print_devices(dv.visible_devices(a.actor or owner), pinned)
        return 0

    if a.approve_key:
        marker = turn_context()
        if marker:
            print(f"REFUSED: letting {a.slug} use another app's key is a super admin's own "
                  f"decision, and this is a turn ({marker} is set). Ask one to run "
                  f"tools/app_run.py {a.slug} --approve-key --as <their email> in a shell on "
                  "the server; do not write the approval any other way.", file=sys.stderr)
            return 3
        if str(REPO) not in sys.path:
            sys.path.insert(0, str(REPO))
        from neo.domain import org_apps  # noqa: WPS433
        try:
            done = org_apps.approve_borrowed_key(a.slug, actor=a.actor or "")
        except (PermissionError, ValueError) as e:
            print(f"REFUSED: {e}", file=sys.stderr)
            return 3
        print(f"approved: {a.slug} may use {', '.join(done['keys'])}. A service app must be "
              "installed and started again.")
        return 0
    if a.permissions or a.grant or a.revoke:
        if str(REPO) not in sys.path:  # neo.* lives at the repo root
            sys.path.insert(0, str(REPO))
        from neo.domain import org_apps  # noqa: WPS433
        try:
            if a.grant:
                org_apps.grant_permission(a.slug, a.grant, actor=a.actor or "")
            if a.revoke:
                org_apps.revoke_permission(a.slug, a.revoke, actor=a.actor or "")
        except PermissionError:
            print(f"REFUSED: only {a.slug}'s owner can change its permissions",
                  file=sys.stderr)
            return 3
        except ValueError as e:
            print(f"REFUSED: {e}", file=sys.stderr)
            return 3
        print(json.dumps(org_apps.permission_state(a.slug), indent=1))
        return 0

    if (a.set_ui or a.rm_ui or a.set_script) and turn_context():
        return _change_from_turn(a)

    if a.set_ui or a.list_ui or a.rm_ui:
        if str(REPO) not in sys.path:  # neo.* lives at the repo root
            sys.path.insert(0, str(REPO))
        from neo.domain import app_ui  # noqa: WPS433
        try:
            if a.set_ui:
                root = Path(a.set_ui).resolve()
                if not root.is_dir():
                    print(f"{a.set_ui} is not a directory", file=sys.stderr)
                    return 2
                files = sorted(f for f in root.rglob("*") if f.is_file())
                if not any(f.name in app_ui.ENTRY_CANDIDATES for f in files
                           if f.parent == root):
                    print("REFUSED: that folder has no index.html at its root — "
                          "without one there is nothing for a launch to open",
                          file=sys.stderr)
                    return 3
                for f in files:
                    rel = f.relative_to(root).as_posix()
                    out = app_ui.put_file(a.slug, rel, f.read_bytes(),
                                          actor=a.actor or "")
                    print(f"  {out['path']}  {out['bytes']} bytes  v{out['version']}")
            if a.rm_ui:
                gone = app_ui.delete_file(a.slug, a.rm_ui, actor=a.actor or "")
                print(f"{'deleted' if gone else 'no such file'}: {a.rm_ui}")
        except PermissionError:
            print(f"REFUSED: only {a.slug}'s owner can change its UI", file=sys.stderr)
            return 3
        except ValueError as e:
            print(f"REFUSED: {e}", file=sys.stderr)
            return 3
        _print_ui(app_ui.ui_summary(a.slug), app_ui.list_files(a.slug),
                  app_ui.list_versions(a.slug, limit=20) if a.list_ui else None)
        return 0

    if a.set_script:
        if str(REPO) not in sys.path:  # neo.* lives at the repo root
            sys.path.insert(0, str(REPO))
        from neo.domain import app_automations as store  # noqa: WPS433
        try:
            out = store.set_automation(a.slug, Path(a.set_script).read_text(), actor=a.actor or "",
                                       kind=a.kind, note=a.note)
        except ValueError as e:
            print(f"REFUSED: {e}", file=sys.stderr)
            return 3
        print(json.dumps(out))
        return 0

    if a.task is None:
        print("--task is required to run (the requester comes from the task)", file=sys.stderr)
        return 2
    params = {}
    for kv in a.param:
        k, _, v = kv.partition("=")
        params[k] = v
    # The host takes WHICH task and WHO from the turn's own token, and asks the
    # person before the run, unless they gave this app a standing approval.
    out = _host("POST", "/internal/apps/run", {
        "slug": a.slug, "task_number": a.task, "params": params, "device_host": a.device_host,
        "device": a.device, "files": a.file}, timeout=_run_timeout())
    out = _wait(out)
    if not out.get("ok") or out.get("status") != "sent":
        return _say_not_done(out)
    out = out.get("result") or {}
    for line in out.get("log") or []:
        print(line)
    if out.get("egress_denied"):
        print(f"[app_run] egress denied to: {', '.join(out['egress_denied'])}", file=sys.stderr)
    if out.get("error"):
        print(f"[app_run] {out.get('status')}: {out['error']}", file=sys.stderr)
    print("RESULT: " + json.dumps(out.get("result"), default=str))
    for card in out.get("cards") or []:
        print("[DRAFT_CARD: " + json.dumps(card) + "]")
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
