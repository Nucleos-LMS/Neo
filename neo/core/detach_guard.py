#!/usr/bin/env python3
"""Detach guard: refuse background work that dies with the turn.

A turn's harness-tracked background work — ``Bash`` with
``run_in_background`` and background subagents (``Agent``/``Task``, which
default to background) — is reaped with its whole process tree when the
turn's process exits. The model is never told; the job just stops, and no
result ever comes back.

Long batches and test suites launched this way stop when the reply that
started them ends, and nobody is told. A written "never do this" is not
enough when other prompt text recommends ``run_in_background``; this is the
enforcement.

Rules (``evaluate``):

* ``Bash`` with ``run_in_background`` truthy → deny, pointing at
  ``tools/detach.py``.
* ``Agent``/``Task`` unless ``run_in_background`` is explicitly ``False``
  → deny. A FOREGROUND subagent finishes inside the turn and is fine.
* Everything else is allowed. ``NEO_DETACH_GUARD=0`` (legacy ``ECHO_DETACH_GUARD=0``) disables. Every error
  fails OPEN.

Same shape as ``bounded_reads``: in-process SDK PreToolUse callback
(installed by ``neo/core/engine.build_claude_options`` on every turn) and a
stdin hook script (exit 2 + stderr = deny).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional


def _env_get(name, default=None, environ=None):
    """NEO_<x> first, legacy ECHO_<x> second (stdlib copy of neo.core.config.env_get)."""
    e = os.environ if environ is None else environ
    b = name[4:] if name.startswith("NEO_") else name[5:] if name.startswith("ECHO_") else name
    return e["NEO_" + b] if "NEO_" + b in e else e.get("ECHO_" + b, default)

ENV_FLAG = "NEO_DETACH_GUARD"
LOG_NAME = "detach-guard.log"
# This file also runs as a standalone hook script (no package on sys.path),
# so the repo is resolved with the stdlib: the instance's ECHO_REPO_DIR, else
# the tree this file lives in (same rule as neo.core.paths.repo_dir).
LAUNCHER = os.path.join(
    _env_get("NEO_REPO_DIR")
    or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "tools", "detach.py")

_HOW = (
    "neo detach launch <short-name> -- <command ...> (the same as "
    f"python3 {LAUNCHER} launch ...)  — it hands the "
    "job to cron's cgroup (so it survives this turn AND a neo-sessions "
    "restart), writes log/exit/DONE under .echo-jobs/<name>/, and wakes THIS "
    "thread with a turn when the job finishes (plus a fallback check-in). "
    "Then tell the user what is QUEUED (say running only once `neo detach "
    "status <name>` shows alive, or launch with --wait-start 50) and end "
    "the turn. A wait of a few "
    "minutes or less: just run it in the foreground."
)

BASH_REASON = (
    "run_in_background is reaped when this turn ends — the job dies silently "
    "and no result comes back. Use instead: " + _HOW
)

AGENT_REASON = (
    "A background subagent is killed when this turn ends. Pass "
    "run_in_background: false for work that finishes inside this turn; for "
    "long work use: " + _HOW
)


def enabled(env: Optional[dict] = None) -> bool:
    e = os.environ if env is None else env
    return (_env_get(ENV_FLAG, None, e) or "1").strip().lower() not in ("0", "off", "false", "no")


def _truthy(v: Any) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def evaluate(tool_name: str, tool_input: dict | None, *,
             env: Optional[dict] = None) -> Optional[str]:
    """A denial reason, or None to allow. Never raises."""
    try:
        if not enabled(env):
            return None
        ti = tool_input if isinstance(tool_input, dict) else {}
        if tool_name == "Bash":
            return BASH_REASON if _truthy(ti.get("run_in_background")) else None
        if tool_name in ("Agent", "Task"):
            bg = ti.get("run_in_background")
            if bg is False or (isinstance(bg, str) and bg.strip().lower() == "false"):
                return None
            return AGENT_REASON
        return None
    except Exception:  # noqa: BLE001 — fail OPEN, always
        return None


def log_denial(workspace: str | Path | None, tool_name: str) -> None:
    """Append one line per denial to .claude/detach-guard.log. Never raises."""
    try:
        if not workspace:
            return
        import time

        d = Path(workspace) / ".claude"
        d.mkdir(parents=True, exist_ok=True)
        with open(d / LOG_NAME, "a", encoding="utf-8") as f:
            f.write(f"{int(time.time())}\t{tool_name}\n")
    except Exception:  # noqa: BLE001
        pass


def hook_callback(workspace: str | Path | None):
    """SDK PreToolUse hook: deny with a reason, or {} to leave it alone."""
    async def _on_pre_tool_use(input_data: Any, tool_use_id: Any, context: Any) -> dict:
        try:
            data = input_data if isinstance(input_data, dict) else {}
            name = str(data.get("tool_name") or "")
            why = evaluate(name, data.get("tool_input") or {})
            if not why:
                return {}
            log_denial(workspace, name)
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                           "permissionDecision": "deny",
                                           "permissionDecisionReason": why}}
        except Exception:  # noqa: BLE001 — never fail a turn
            return {}

    return _on_pre_tool_use


def main() -> int:
    """Hook-script form: JSON on stdin, exit 2 + stderr to deny, 0 to allow."""
    import json
    import sys

    try:
        payload = json.load(sys.stdin)
        name = str(payload.get("tool_name") or "")
        why = evaluate(name, payload.get("tool_input") or {})
    except Exception:  # noqa: BLE001
        return 0
    if why:
        log_denial(payload.get("cwd") or _env_get("NEO_WORKSPACE"), name)
        print("Blocked (detach guard): " + why, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
