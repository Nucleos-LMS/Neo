#!/usr/bin/env python3
"""Bounded reads: keep tool dumps out of a turn's context.

Every step of a turn re-reads every earlier tool result. One unbounded
``Read`` of a 5,000-line file, or one ``grep -r`` across the repo, then
rides on every later step of that turn — thread 3557 re-read
~500k cached tokens per turn that way. This is cost hygiene, not a
permission: it applies to EVERY turn, super admin included, and it only
refuses the handful of shapes that are a dump by construction. When in
doubt it allows.

Rules (``evaluate``):

* ``Read`` with no ``limit`` on a file over ``MAX_LINES`` lines → deny,
  naming the line count and the bounded forms.
* ``Bash`` that is exactly a ``cat <file>``, a ``head -n N <file>`` with
  N >= 1000, or a ``sed -n 'a,bp' <file>`` spanning >= 1000 lines, where
  the file is over ``MAX_LINES`` → deny. A pipe after it means the caller
  is already bounding; allowed.
* ``Bash`` running ``grep -r``/``-R`` (or ``/bin/grep``, ``rg``) with no
  bound — no ``-l``/``-L``/``-c``/``-m``, no ``| head``/``| wc``/``| tail``
  → deny.
* Everything else — writes, edits, git, tests, pipes, unknown shapes — is
  allowed. ``NEO_BOUNDED_READS=0`` (legacy ``ECHO_BOUNDED_READS=0``) disables the guard.

The same ``evaluate`` runs in-process as an SDK PreToolUse hook
(``neo/core/engine.build_claude_options``) and as this file run as a script
on hook JSON from stdin (exit 2 + stderr = deny, exactly like the workspace
guard). A denial is logged once per (workspace, tool) to
``<workspace>/.claude/bounded-reads.log``; nothing here touches the DB.
Every error fails OPEN.
"""
from __future__ import annotations

import os
import re
import shlex
from pathlib import Path
from typing import Any, Optional


def _env_get(name, default=None, environ=None):
    """NEO_<x> first, legacy ECHO_<x> second (stdlib copy of neo.core.config.env_get)."""
    e = os.environ if environ is None else environ
    b = name[4:] if name.startswith("NEO_") else name[5:] if name.startswith("ECHO_") else name
    return e["NEO_" + b] if "NEO_" + b in e else e.get("ECHO_" + b, default)

MAX_LINES = 400
BIG_HEAD = 1000
ENV_FLAG = "NEO_BOUNDED_READS"
LOG_NAME = "bounded-reads.log"

_GREP_BIN = re.compile(r"(^|/)(grep|egrep|fgrep|rg|ugrep)$")


def enabled(env: Optional[dict] = None) -> bool:
    e = os.environ if env is None else env
    return (_env_get(ENV_FLAG, None, e) or "1").strip().lower() not in ("0", "off", "false", "no")


def count_lines(path: str | Path, *, cap: int = 200_000) -> int:
    """Newlines in the file, counted up to ``cap`` (a 5k-line verdict does not
    need the exact figure for a 2M-line file). -1 when unreadable."""
    try:
        n = 0
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1 << 16)
                if not chunk:
                    break
                n += chunk.count(b"\n")
                if n >= cap:
                    return cap
        return n
    except OSError:
        return -1


_BINARY_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff",
    ".heic", ".heif", ".ico", ".pdf",
})


def _is_binary(p: Path) -> bool:
    """A file the Read tool renders rather than dumps as text: a known image
    or PDF suffix, or a NUL byte in the first 8 KiB. Errors → False (the
    line rule then decides, as before)."""
    if p.suffix.lower() in _BINARY_SUFFIXES:
        return True
    try:
        with open(p, "rb") as f:
            return b"\0" in f.read(8192)
    except OSError:
        return False


def _resolve(path: str, cwd: Optional[str]) -> Path:
    p = Path(os.path.expanduser(path))
    if not p.is_absolute() and cwd:
        p = Path(cwd) / p
    return p


def _read_reason(tool_input: dict, cwd: Optional[str]) -> Optional[str]:
    path = str(tool_input.get("file_path") or "").strip()
    if not path:
        return None
    if tool_input.get("limit") not in (None, "", 0):
        return None
    p = _resolve(path, cwd)
    if not p.is_file():
        return None
    if _is_binary(p):
        # Images and PDFs reach the model as pixels/pages, not lines; their
        # "newline" count is noise. Denying them blocked every turn from
        # seeing an attached screenshot (thread: a
        # 1640x2360 PNG was "4547 lines").
        return None
    n = count_lines(p)
    if n <= MAX_LINES:
        return None
    shown = f"{n}" if n < 200_000 else "200000+"
    return (f"read a range: this file is {shown} lines; pass offset/limit, "
            f"or grep for what you need")


def _file_arg(tokens: list[str], cwd: Optional[str]) -> Optional[Path]:
    """The one file operand of a cat/head/sed, or None when it is not that shape."""
    files = [t for t in tokens if not t.startswith("-")]
    if len(files) != 1:
        return None
    p = _resolve(files[0], cwd)
    return p if p.is_file() else None


def _bash_reason(command: str, cwd: Optional[str]) -> Optional[str]:
    cmd = (command or "").strip()
    if not cmd:
        return None
    # A pipeline or a chain is the caller bounding or composing; only the
    # BARE dump shapes are judged.
    bare = "|" not in cmd and "&&" not in cmd and ";" not in cmd and ">" not in cmd
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return None
    if not tokens:
        return None
    prog = tokens[0].rsplit("/", 1)[-1]

    if bare and prog == "cat" and len(tokens) == 2:
        p = _file_arg(tokens[1:], cwd)
        if p is not None:
            n = count_lines(p)
            if n > MAX_LINES:
                return (f"cat dumps {n} lines into the context: use head -n 50, "
                        f"sed -n 'a,bp', or grep for what you need")
        return None

    if bare and prog == "head":
        m = re.match(r"^head\s+(?:-n\s*|-)(\d+)\s+(\S+)\s*$", cmd.rsplit("/", 1)[-1] if cmd.startswith("/") else cmd)
        if m and int(m.group(1)) >= BIG_HEAD:
            p = _resolve(m.group(2), cwd)
            if p.is_file() and count_lines(p) > MAX_LINES:
                return (f"head -n {m.group(1)} is a dump: read a range under "
                        f"{BIG_HEAD} lines, or grep for what you need")
        return None

    if bare and prog == "sed":
        m = re.search(r"-n\s+'?(\d+),(\d+)p'?\s+(\S+)\s*$", cmd)
        if m and int(m.group(2)) - int(m.group(1)) >= BIG_HEAD:
            p = _resolve(m.group(3), cwd)
            if p.is_file() and count_lines(p) > MAX_LINES:
                return (f"sed -n {m.group(1)},{m.group(2)}p spans "
                        f"{int(m.group(2)) - int(m.group(1))} lines: read a range "
                        f"under {BIG_HEAD}, or grep for what you need")
        return None

    # grep -r with no bound. Judged on the FIRST command of a pipeline too:
    # `grep -rn x . | head` is bounded, `grep -rn x .` alone is not.
    first = cmd.split("|", 1)[0].strip()
    try:
        ftok = shlex.split(first)
    except ValueError:
        return None
    if not ftok or not _GREP_BIN.search(ftok[0]):
        return None
    flags = [t for t in ftok[1:] if t.startswith("-") and not t.startswith("--")]
    joined = "".join(f.lstrip("-") for f in flags)
    long_flags = [t for t in ftok[1:] if t.startswith("--")]
    recursive = ("r" in joined or "R" in joined
                 or any(f in ("--recursive", "--dereference-recursive") for f in long_flags))
    if not recursive and ftok[0].rsplit("/", 1)[-1] != "rg":
        return None
    bounded = (any(c in joined for c in ("l", "L", "c"))
               or any(f.startswith("-m") for f in flags)
               or any(f.startswith(("--max-count", "--files-with-matches", "--count")) for f in long_flags)
               or re.search(r"\|\s*(head|tail|wc)\b", cmd) is not None)
    if bounded:
        return None
    return ("grep -r without a bound dumps every match into the context: add "
            "-l, -c, -m N, or | head -n 50")


def evaluate(tool_name: str, tool_input: dict | None, *, cwd: Optional[str] = None,
             env: Optional[dict] = None) -> Optional[str]:
    """A denial reason, or None to allow. Never raises."""
    try:
        if not enabled(env):
            return None
        ti = tool_input or {}
        if tool_name == "Read":
            return _read_reason(ti, cwd)
        if tool_name == "Bash":
            return _bash_reason(str(ti.get("command") or ""), cwd)
        return None
    except Exception:  # noqa: BLE001 — fail OPEN, always
        return None


def log_denial(workspace: str | Path | None, tool_name: str, reason: str) -> bool:
    """Append one line per (workspace, tool) to .claude/bounded-reads.log.
    Returns True when a line was written. Never raises."""
    try:
        if not workspace:
            return False
        d = Path(workspace) / ".claude"
        d.mkdir(parents=True, exist_ok=True)
        p = d / LOG_NAME
        tag = f"{tool_name}\t"
        if p.exists() and any(line.startswith(tag) for line in p.read_text(errors="replace").splitlines()):
            return False
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"{tool_name}\t{reason}\n")
        return True
    except Exception:  # noqa: BLE001
        return False


def hook_callback(workspace: str | Path | None):
    """An SDK PreToolUse hook (async, (input_data, tool_use_id, context)) that
    denies with a reason or returns {} to leave the decision alone."""
    async def _on_pre_tool_use(input_data: Any, tool_use_id: Any, context: Any) -> dict:
        try:
            data = input_data if isinstance(input_data, dict) else {}
            why = evaluate(str(data.get("tool_name") or ""), data.get("tool_input") or {},
                           cwd=str(data.get("cwd") or workspace or "") or None)
            if not why:
                return {}
            log_denial(workspace, str(data.get("tool_name") or ""), why)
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
    except Exception:  # noqa: BLE001
        return 0
    try:
        ws = payload.get("cwd") or _env_get("NEO_WORKSPACE")
        why = evaluate(str(payload.get("tool_name") or ""), payload.get("tool_input") or {},
                       cwd=str(ws or "") or None)
    except Exception:  # noqa: BLE001
        return 0
    if why:
        log_denial(ws, str(payload.get("tool_name") or ""), why)
        print("Blocked (bounded reads): " + why, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
