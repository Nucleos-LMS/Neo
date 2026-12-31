#!/usr/bin/env python3
"""``neo pane`` — the requester's right-pane browser from a shell.

Browser sequences run as background jobs, with vault access by default. So:

  * A browser SEQUENCE (a sign-in, a card swap, anything over one step) is a
    BACKGROUND JOB:  ``neo pane run swap.py``  (a detach job: it survives the
    turn, gets its own vault-fill credential by default, wakes the thread
    when it ends) or ``neo pane pilot "<goal>"`` (always backgrounded).
  * ONE quick step from the chat turn is fine: status / read / screenshot /
    goto / click / type / key / act. Each is clamped to 45s and the turn's
    foreground budget lets them through after its 60s cap.

Subcommands (all print one JSON object; never a secret, never image bytes):

  status                         what the pane shows (tabs, device, pilot_run)
  read                           page text + visible controls
  screenshot [--out FILE]        writes a JPEG, prints its path
  goto URL | click (--selector S | --text T) | type TEXT [--selector S] [--clear]
  key KEY | act ACTION [k=v ...] one step of any pane_act action
  download (--click S|T | --selector S | --text T) [--save-as NAME] [--wait SECS]
                                 click a Download control and save the file
                                 into THIS task's attachments/; prints
                                 {ok, filename, bytes, path, source}. Works on
                                 fetch/blob buttons with no href
                                 and on a desktop (bridge) tab.
                                 No click flag = arm and wait for the human's
                                 click. One file per step; every popup it
                                 opens is closed.
  scroll [nx=X ny=Y dy=PX dx=PX] a real mouse wheel at (nx, ny)
                                 (default centre, dy=800 down; negative dy = up).
                                 Scrolls the inner container under that point,
                                 e.g. a Stripe page that ignores keys.
                                 Same as: act scroll nx=0.5 ny=0.5 dy=800
  vault-list                     the requester's vault, REDACTED (id, label, kind, url, last4)
  vault-fill ENTRY [--field both|username|password]
  vault-card-fill ENTRY          card number/exp/cvc/name/zip, incl. Stripe-style
                                 cross-origin iframes; NEVER presses Pay/Subscribe
  vault-signin ENTRY | vault-otp ENTRY [--submit]
  pilot GOAL [--vault-entry ID] [--url URL]   Pane Pilot, always background
  run SCRIPT [ARGS...] [--name N] [--no-vault]  launch SCRIPT as a detach job

Common: --task N (default $NEO_TASK_NUMBER, or the job credential's task),
--tab ID, --platform P, --wait-for-control SECS (max 30), --timeout SECS (max 40; the shell cap is 45).

Home VM: --tab homevm (or homevm:<device_id>) aims a step at your own home VM
(the pane's Home VM tab): screenshot, type --text, key --key, scroll,
goto --url, act click x=.. y=.. (or nx= ny=), act back|forward|reload,
act paste text=.. [set_only=1], act copy [cut=1]. Selectors do not apply.

Auth: a job's own ``NEO_JOB_TOKEN`` when set (pane-only, audited, revoked at
job exit), else the turn's ``NEO_TURN_TOKEN``. Vault steps fill server-side
and answer booleans only; reveal is never reachable from here.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

STEP_MAX_S = 40.0          # inside the foreground budget's 45s shell cap for one pane step
STEP_DEFAULT_S = 30.0
WAIT_MAX_S = 30.0          # wait_for_control rides inside the same 40s
STEPS = ("status", "read", "screenshot", "goto", "click", "type", "key", "scroll", "act",
         "download",
         "vault-list", "vault-fill", "vault-card-fill", "vault-signin", "vault-otp")
BACKGROUND = ("pilot", "run")
_SECRETISH = re.compile(r"^(.*_)?(password|secret|token|cvc|cvv|pan|card_number|otp_code)$", re.I)
_VAULT_LIST_KEYS = ("id", "label", "kind", "url", "urls", "username", "last4", "brand",
                    "has_totp", "has_password", "shared", "owner")


def _sb():
    from neo.domain import social_browser
    return social_browser


def _neo_env(base: str, default: str = "") -> str:
    """NEO_<base>, else the legacy ECHO_<base>, else ``default`` (stdlib-only:
    this file runs by path, without the neo package)."""
    for prefix in ("NEO_", "ECHO_"):
        v = os.environ.get(prefix + base)
        if v:
            return v
    return default


def default_task() -> int | None:
    v = _neo_env("TASK_NUMBER").strip()
    if v.isdigit():
        return int(v)
    from neo.core import job_credential as jc
    tok = jc.current_token()
    if tok:
        return jc.peek_task(tok)
    return None


def clamp_step(timeout: float | None, wait: float | None) -> tuple[float, float]:
    """(timeout, wait_for_control) so timeout + wait <= STEP_MAX_S."""
    w = max(0.0, min(float(wait or 0), WAIT_MAX_S))
    t = float(timeout) if timeout else STEP_DEFAULT_S
    t = max(5.0, min(t, STEP_MAX_S - w))
    return t, w


def scrub(out):
    """Drop anything that is not for a terminal: image bytes, and any key
    that smells like a secret (a pane answer never carries one; belt and
    braces)."""
    if isinstance(out, dict):
        return {k: scrub(v) for k, v in out.items()
                if k.startswith("filled_")
                or (k not in ("jpeg_b64", "png_b64", "image_b64")
                    and not _SECRETISH.match(k))}
    if isinstance(out, list):
        return [scrub(v) for v in out]
    return out


# A site that walls the pane / test Chrome (an automation-attached browser).
# The home VM is an ordinary browser on the requester's own Mac: route there.
_WALLS = (
    ("google", re.compile(r"this browser or app may not be secure|couldn.t sign you in", re.I)),
    ("cloudflare", re.compile(r"verify you are human|checking (if the site connection is secure|your browser)"
                              r"|just a moment\.\.\.|cf-chl|attention required! \| cloudflare", re.I)),
    ("bot_check", re.compile(r"unusual traffic|are you a robot|automated (queries|access)|bot detected"
                             r"|access denied.{0,40}(bot|automation)|perimeterx|px-captcha|datadome", re.I)),
)


def wall_hint(out) -> dict | None:
    """``{"wall", "next"}`` when a pane answer shows a site refusing this
    browser: the next step is the home VM (``neo vm``), not a retry."""
    texts: list[str] = []

    def walk(v, depth=0):
        if depth > 4 or len(texts) > 200:
            return
        if isinstance(v, str):
            texts.append(v[:20000])
        elif isinstance(v, dict):
            for k, x in v.items():
                if k not in ("jpeg_b64", "png_b64", "image_b64"):
                    walk(x, depth + 1)
        elif isinstance(v, list):
            for x in v[:50]:
                walk(x, depth + 1)
    walk(out)
    blob = "\n".join(texts)
    for name, rx in _WALLS:
        if rx.search(blob):
            return {"wall": name,
                    "next": ("this site walls the pane browser: use the home VM, an ordinary "
                             "browser on your own Mac: neo vm new-tab <url> (then neo vm "
                             "screenshot / click / type); neo vm lease --why ... around a sign-in and "
                             "neo vm unlease after; a saved password: neo vm vault-fill <entry> (a "
                             "code: neo vm vault-otp <entry>), else the person's step: neo vm "
                             "handoff \"<ask>\" (neo vm --help; card: neo/core/cards/pane.md)")}
    return None


def _kv(pairs: list[str]) -> dict:
    out: dict = {}
    for p in pairs:
        if "=" not in p:
            raise SystemExit(f"expected k=v, got {p!r}")
        k, v = p.split("=", 1)
        if v.lower() in ("true", "false"):
            out[k] = v.lower() == "true"
        elif re.fullmatch(r"-?\d+", v):
            out[k] = int(v)
        else:
            out[k] = v
    return out


def _act(a, action: str, **args) -> dict:
    t, w = clamp_step(a.timeout, a.wait_for_control)
    if w:
        args["wait_for_control"] = w
        args.setdefault("why", a.why or f"neo pane {action}")
    if a.tab:
        args["tab"] = a.tab
    if a.platform:
        args["platform"] = a.platform
    return _sb().pane_act(a.task, action, timeout=t, **args)


def download_args(a) -> dict:
    """The ``download`` act's args (the server picks where it saves)."""
    args: dict = {}
    if a.selector:
        args["selector"] = a.selector
    elif a.text:
        args["text"] = a.text
    elif a.click:
        args["click"] = a.click
    if a.save_as:
        args["save_as"] = a.save_as
    if a.wait:
        args["wait"] = float(a.wait)
    return args


def do_step(a) -> dict:
    op = a.op
    if op == "download":
        if a.timeout is None:
            a.timeout = STEP_MAX_S  # the click + the wait for the file
        return _act(a, "download", **download_args(a))
    if op == "status":
        t, _ = clamp_step(a.timeout, 0)
        return _sb().pane_status(a.task, timeout=min(t, 15.0))
    if op == "vault-list":
        out = _sb()._pane_call("GET", "/api/vault", timeout=min(clamp_step(a.timeout, 0)[0], 15.0))
        rows = out.get("entries") if isinstance(out, dict) else None
        if rows is None and isinstance(out, dict) and isinstance(out.get("items"), list):
            rows = out["items"]
        if not isinstance(rows, list):
            return out if isinstance(out, dict) else {"ok": False, "error": "bad answer"}
        return {"ok": True, "entries": [{k: r.get(k) for k in _VAULT_LIST_KEYS if k in r}
                                        for r in rows if isinstance(r, dict)]}
    if op == "read":
        return _act(a, "read")
    if op == "screenshot":
        out = _act(a, "screenshot")
        b64 = out.get("jpeg_b64") if isinstance(out, dict) else None
        if b64:
            path = Path(a.out or f"pane-{a.task}-{int(time.time())}.jpg").resolve()
            path.write_bytes(base64.b64decode(b64))
            out = dict(out, screenshot=str(path))
        return out
    if op == "goto":
        return _act(a, "goto", url=a.url)
    if op == "click":
        if not (a.selector or a.text):
            raise SystemExit("click needs --selector or --text")
        return _act(a, "click", **({"selector": a.selector} if a.selector else {"text": a.text}))
    if op == "type":
        args = {"text": a.text}
        if a.selector:
            args["selector"] = a.selector
        if a.clear:
            args["clear"] = True
        return _act(a, "type", **args)
    if op == "key":
        return _act(a, "key", key=a.key)
    if op == "scroll":
        args = {k: v for k, v in _kv(a.args).items() if k in ("nx", "ny", "dx", "dy")}
        args.update({k: getattr(a, k) for k in ("nx", "ny", "dx", "dy")
                     if getattr(a, k) is not None})
        return _act(a, "scroll", **args)
    if op == "act":
        return _act(a, a.action, **_kv(a.args))
    if op == "vault-fill":
        return _act(a, "vault_fill", entry_id=a.entry, field=a.field)
    if op == "vault-card-fill":
        return _act(a, "vault_card_fill", entry_id=a.entry)
    if op == "vault-signin":
        return _act(a, "vault_signin", entry_id=a.entry)
    if op == "vault-otp":
        return _act(a, "vault_otp", entry_id=a.entry, submit=bool(a.submit))
    raise SystemExit(f"unknown step {op}")


def do_pilot(a) -> dict:
    # ALWAYS background: the chat never blocks on a browser run.
    return _sb().pane_pilot(a.task, a.goal, vault_entry_id=a.vault_entry, url=a.url,
                            platform=a.platform, tab=a.tab, background=True,
                            timeout=min(clamp_step(a.timeout, 0)[0], 30.0))


def run_argv(a) -> list[str]:
    """The detach launch argv for ``neo pane run``."""
    script = Path(a.script)
    if not script.exists():
        raise SystemExit(f"no such script: {a.script}")
    script = script.resolve()
    if script.suffix == ".py":
        from neo.core import paths  # noqa: WPS433
        interp = [paths.venv_python()]
    elif script.suffix in (".sh", ".bash"):
        interp = ["bash"]
    else:
        interp = []
    name = a.name or f"pane-{re.sub(r'[^A-Za-z0-9._-]', '-', script.stem)[:40]}-{int(time.time())}"
    argv = [sys.executable, str(REPO / "tools" / "detach.py"), "launch", name]
    if a.no_vault:
        argv.append("--no-vault")
    if a.check_in_min:
        argv += ["--check-in-min", str(a.check_in_min)]
    return argv + ["--", *interp, str(script), *a.script_args]


def do_run(a) -> int:
    env = dict(os.environ)
    if a.task:
        env["NEO_TASK_NUMBER"] = str(a.task)
    return subprocess.call(run_argv(a), env=env)


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="neo pane", description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__.split("\n\n", 1)[1])
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--task", type=int, default=None)
    common.add_argument("--tab", default=None)
    common.add_argument("--platform", default=None)
    common.add_argument("--timeout", type=float, default=None)
    common.add_argument("--wait-for-control", type=float, default=0)
    common.add_argument("--why", default=None)
    sub = ap.add_subparsers(dest="op", required=True)
    for n in ("status", "read", "vault-list"):
        sub.add_parser(n, parents=[common])
    sub.add_parser("screenshot", parents=[common]).add_argument("--out", default=None)
    sub.add_parser("goto", parents=[common]).add_argument("url")
    p = sub.add_parser("click", parents=[common])
    p.add_argument("--selector")
    p.add_argument("--text")
    p = sub.add_parser("type", parents=[common])
    p.add_argument("text")
    p.add_argument("--selector")
    p.add_argument("--clear", action="store_true")
    sub.add_parser("key", parents=[common]).add_argument("key")
    p = sub.add_parser("download", parents=[common])
    p.add_argument("--click", default=None, help="a selector, else visible text")
    p.add_argument("--selector", default=None)
    p.add_argument("--text", default=None)
    p.add_argument("--save-as", default=None)
    p.add_argument("--wait", type=float, default=None, help="secs to wait for the file (max 28)")
    p = sub.add_parser("scroll", parents=[common])
    for k in ("nx", "ny", "dx", "dy"):
        p.add_argument(f"--{k}", type=float, default=None)
    p.add_argument("args", nargs="*", help="k=v form: nx=0.5 ny=0.7 dy=800")
    p = sub.add_parser("act", parents=[common])
    p.add_argument("action")
    p.add_argument("args", nargs="*")
    p = sub.add_parser("vault-fill", parents=[common])
    p.add_argument("entry")
    p.add_argument("--field", default="both", choices=("both", "username", "password"))
    for n in ("vault-card-fill", "vault-signin"):
        sub.add_parser(n, parents=[common]).add_argument("entry")
    p = sub.add_parser("vault-otp", parents=[common])
    p.add_argument("entry")
    p.add_argument("--submit", action="store_true")
    p = sub.add_parser("pilot", parents=[common])
    p.add_argument("goal")
    p.add_argument("--vault-entry", default=None)
    p.add_argument("--url", default=None)
    p = sub.add_parser("run", parents=[common])
    p.add_argument("script")
    p.add_argument("script_args", nargs=argparse.REMAINDER)
    p.add_argument("--name", default=None)
    p.add_argument("--no-vault", action="store_true")
    p.add_argument("--check-in-min", type=int, default=None)
    return ap


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # `run`: our options come BEFORE the script; everything after it is the
    # script's own argv.
    a = parser().parse_args(argv)
    if a.task is None:
        a.task = default_task()
    if a.op == "run":
        return do_run(a)
    if a.task is None:
        print(json.dumps({"ok": False, "error": "no task: pass --task N "
                          "(or run inside a turn / detach job)"}))
        return 2
    out = do_pilot(a) if a.op == "pilot" else do_step(a)
    hint = wall_hint(out) if isinstance(out, dict) else None
    if hint:
        out = dict(out, vm_hint=hint)
    print(json.dumps(scrub(out), indent=2, default=str))
    ok = isinstance(out, dict) and (out.get("ok", True) is not False) and not out.get("error")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
