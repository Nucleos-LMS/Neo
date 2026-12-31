#!/usr/bin/env python3
"""Browser guard: a turn drives a browser through the broker, or not at all.

Rules that live only in prose (skills, prompts, CLAUDE.md) are not enough: a
turn under pressure reaches past them —
a raw ``chromium.launch`` to "just check", a ``connect_over_cdp`` straight at
the bridge that can drive the tab the user is typing in, a ``curl
.../json/new`` that opened windows nothing tracked, an ``app_run`` with no
``--task`` whose tabs belonged to no thread, a ``restart_browser`` that throws
away signed-in sessions.

This is the enforcement, as a PreToolUse hook on EVERY turn (super admin
included). It refuses, in a Bash
command or in a script file the command runs:

* a raw Playwright/Puppeteer launch or CDP connect (Python and Node):
  ``chromium.launch``, ``launch_persistent_context``, ``connect_over_cdp``,
  ``connectOverCDP``, ``puppeteer.launch/connect``, ``chromium.connect``;
* the DevTools HTTP/websocket surface: ``/json/new|list|close|activate|
  version``, ``devtools/browser|page/…``, ``--remote-debugging-port``, ``:9222``;
* a device browser restart/reset (``restart_browser``, ``reset_browser_profile``,
  ``relaunch_app``, ``clean_signin`` on ``/api/desktop/devices/…/command`` or
  ``neo device restart-browser``) — that is the human's tap;
* ``tools/app_run.py <slug>`` RUN without ``--task`` (management flags such
  as ``--set-script`` / ``--grant`` are not runs).

ALLOWED: the same code aimed ONLY at loopback / ``file://`` pages with no
CDP connect (local SPA QA, the product-shot tool), and anything run under
``pytest``. ``NEO_BROWSER_GUARD=0`` disables. Every internal error fails OPEN
(a guard is never fatal to a turn); the server broker is the boundary, this
is the ordinary-path refusal that tells the model what to do instead.

Standalone: stdlib only, so it also runs as a hook script.
"""
from __future__ import annotations

import os
import re
import shlex
from pathlib import Path
from typing import Any, Optional


def _env_get(name, default=None, environ=None):
    e = os.environ if environ is None else environ
    b = name[4:] if name.startswith("NEO_") else name[5:] if name.startswith("ECHO_") else name
    return e["NEO_" + b] if "NEO_" + b in e else e.get("ECHO_" + b, default)


ENV_FLAG = "NEO_BROWSER_GUARD"
LOG_NAME = "browser-guard.log"
_SCAN_BYTES = 400_000

INSTEAD = (
    "Drive a browser through the broker instead: one visible step at a time "
    "with `neo pane` (POST /api/browser-pane/<task>/act — goto/click/type/read/"
    "screenshot; the human sees it in the pane), or a stored app automation "
    "with `python3 tools/app_run.py <slug> --task <N>` (leased, its tabs and "
    "popups registered to this thread and closed at the end).")

# launches and connects: Python + Node spellings
LAUNCH = re.compile(
    r"\b(?:chromium|firefox|webkit)\s*\.\s*(?:launch(?:_persistent_context|PersistentContext)?"
    r"|launch_server|launchServer)\s*\(|"
    r"\blaunch_persistent_context\s*\(|\blaunchPersistentContext\s*\(")
CONNECT = re.compile(
    r"\bconnect_over_cdp\s*\(|\bconnectOverCDP\s*\(|"
    r"\b(?:chromium|firefox|webkit)\s*\.\s*connect\s*\(|"
    r"\bpuppeteer(?:-core)?['\"]?\)?\s*\.\s*(?:launch|connect)\s*\(|"
    r"\bpuppeteer\.(?:launch|connect)\b|\bbrowserWSEndpoint\b|"
    r"\bchrome-remote-interface\b|\bpychrome\b")
DEVTOOLS = re.compile(
    r"/json/(?:new|list|close|activate|version|protocol)\b|"
    r"devtools/(?:browser|page)/|--remote-debugging-port\b|:9222\b|"
    r"/ws/desktop/cdp-relay\b")
DEVICE_CMD = re.compile(
    r"(?:/api/desktop/devices/[^\s'\"]+/command[\s\S]{0,400}?"
    r"(?:restart_browser|reset_browser_profile|relaunch_app|clean_signin)|"
    r"(?:restart_browser|reset_browser_profile|relaunch_app|clean_signin)"
    r"[\s\S]{0,400}?/api/desktop/devices/[^\s'\"]+/command|"
    r"\bneo\s+device\s+(?:restart-browser|reset-browser|reset-profile|relaunch|clean-signin)\b)")
APP_RUN = re.compile(r"(?:^|[\s;&|(/])app_run\.py\b([^;&|\n]*)")
APP_RUN_MGMT = ("--set-script", "--grant", "--revoke", "--permissions", "--devices",
                "--set-device", "--set-ui", "--list-ui", "--rm-ui", "-h", "--help")
URL = re.compile(r"\b(?:https?|wss?)://([^\s/'\"<>:)]+)")
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]", "::1", "0.0.0.0")
PYTEST = re.compile(r"(?:^|[\s;&|/])(?:py\.test|pytest)\b|-m\s+pytest\b")
SCRIPT_EXT = (".py", ".js", ".mjs", ".cjs", ".ts", ".sh")

REASONS = {
    "launch": ("a raw browser launch is refused in a turn (every browser "
               "Neo drives goes through the broker so the human can see it in the pane "
               "and its tabs are closed for them)."),
    "connect": ("a direct CDP connection is refused in a turn: it drives whatever tab "
                "is in front, which can be the tab the user is typing in."),
    "devtools": ("the DevTools endpoint (/json/*, devtools/*, :9222, the bridge relay) "
                 "is refused in a turn: tabs opened or closed there belong to no "
                 "thread and nobody sees them."),
    "device_cmd": ("restarting or resetting a device browser from a turn is refused: it "
                   "closes the human's tabs and signed-in sessions. Ask the human to tap "
                   "it on the device card."),
    "app_run": ("`tools/app_run.py <slug>` without `--task <N>` is refused: a run's "
                "tabs and popups must belong to a thread so they show in its pane and "
                "close at the end."),
}


def enabled(env: Optional[dict] = None) -> bool:
    e = os.environ if env is None else env
    return (_env_get(ENV_FLAG, None, e) or "1").strip().lower() not in ("0", "off", "false", "no")


def _only_loopback(text: str) -> bool:
    hosts = [h.lower() for h in URL.findall(text)]
    return all(h in LOOPBACK_HOSTS for h in hosts)


def scan_text(text: str) -> Optional[str]:
    """The rule key a piece of code/command breaks, or None."""
    if DEVICE_CMD.search(text):
        return "device_cmd"
    if CONNECT.search(text):
        # connecting to a browser is only ever OK for a test's own loopback
        # Chromium — and a turn's script never is one
        return "connect"
    if DEVTOOLS.search(text):
        # even on loopback: the bridge's relay is ALSO loopback on this box
        return "devtools"
    if LAUNCH.search(text) and not _only_loopback(text):
        return "launch"
    return None


def _app_run_unleased(cmd: str) -> bool:
    for m in APP_RUN.finditer(cmd):
        rest = m.group(1)
        try:
            toks = shlex.split(rest, posix=True)
        except ValueError:
            toks = rest.split()
        if any(t.split("=", 1)[0] in APP_RUN_MGMT for t in toks):
            continue
        positional = [t for t in toks if not t.startswith("-")]
        if not positional:
            continue
        if not any(t == "--task" or t.startswith("--task=") for t in toks):
            return True
    return False


# The repo's own modules are governed by the broker and by the structural test
# (neo/web/tests/test_one_browser_path.py: no launch/connect outside the
# allowlist), not by this hook: it scans what a TURN wrote.
_REPO = Path(_env_get("NEO_REPO_DIR") or Path(__file__).resolve().parents[2]).resolve()


def _workspace_base() -> Optional[Path]:
    try:
        from neo.core.paths import workspace_base
        return Path(workspace_base()).resolve()
    except Exception:  # noqa: BLE001 - no exemption beats a broken guard
        return None


_WS_BASE = _workspace_base()


def _in_repo(p: Path) -> bool:
    try:
        rp = p.resolve()
    except OSError:
        return False
    if _WS_BASE is not None and (rp == _WS_BASE or _WS_BASE in rp.parents):
        return False            # a turn's own workspace may live under the code dir
    return rp == _REPO or _REPO in rp.parents


def _referenced_files(cmd: str, cwd: str | None) -> list[Path]:
    out: list[Path] = []
    try:
        toks = shlex.split(cmd, posix=True)
    except ValueError:
        toks = cmd.split()
    for t in toks:
        t = t.strip("'\"();")
        if not t.endswith(SCRIPT_EXT):
            continue
        p = Path(t)
        if not p.is_absolute() and cwd:
            p = Path(cwd) / p
        try:
            if p.is_file() and not _in_repo(p):
                out.append(p)
        except OSError:
            continue
    return out[:12]


def evaluate(tool_name: str, tool_input: dict | None, *, cwd: str | None = None,
             env: Optional[dict] = None) -> Optional[str]:
    """A denial reason, or None to allow. Never raises."""
    try:
        if not enabled(env):
            return None
        if tool_name != "Bash":
            return None
        ti = tool_input if isinstance(tool_input, dict) else {}
        cmd = str(ti.get("command") or "")
        if not cmd.strip():
            return None
        if _app_run_unleased(cmd):
            return REASONS["app_run"] + " " + INSTEAD
        under_pytest = bool(PYTEST.search(cmd))
        rule = scan_text(cmd)
        if rule == "launch" and under_pytest:
            rule = None
        if rule:
            return REASONS[rule] + " " + INSTEAD
        if not under_pytest:
            for f in _referenced_files(cmd, cwd):
                try:
                    body = f.read_text(errors="replace")[:_SCAN_BYTES]
                except OSError:
                    continue
                rule = scan_text(body)
                if rule:
                    return f"{REASONS[rule]} (in {f.name}) {INSTEAD}"
        return None
    except Exception:  # noqa: BLE001 — fail OPEN, always
        return None


def log_denial(workspace: str | Path | None, tool_name: str, why: str = "") -> None:
    try:
        if not workspace:
            return
        import time
        d = Path(workspace) / ".claude"
        d.mkdir(parents=True, exist_ok=True)
        with open(d / LOG_NAME, "a", encoding="utf-8") as f:
            f.write(f"{int(time.time())}\t{tool_name}\t{why[:120]}\n")
    except Exception:  # noqa: BLE001
        pass


def hook_callback(workspace: str | Path | None):
    """SDK PreToolUse hook: deny with a reason, or {} to leave it alone."""
    async def _on_pre_tool_use(input_data: Any, tool_use_id: Any, context: Any) -> dict:
        try:
            data = input_data if isinstance(input_data, dict) else {}
            name = str(data.get("tool_name") or "")
            why = evaluate(name, data.get("tool_input") or {},
                           cwd=str(data.get("cwd") or workspace or "") or None)
            if not why:
                return {}
            log_denial(workspace, name, why)
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                           "permissionDecision": "deny",
                                           "permissionDecisionReason": why}}
        except Exception:  # noqa: BLE001
            return {}

    return _on_pre_tool_use


def main() -> int:
    import json
    import sys
    try:
        payload = json.load(sys.stdin)
        name = str(payload.get("tool_name") or "")
        why = evaluate(name, payload.get("tool_input") or {}, cwd=payload.get("cwd"))
    except Exception:  # noqa: BLE001
        return 0
    if why:
        log_denial(payload.get("cwd") or _env_get("NEO_WORKSPACE"), name, why)
        print("Blocked (browser guard): " + why, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
