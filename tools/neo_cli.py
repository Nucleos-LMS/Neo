#!/usr/bin/env python3
"""``neo <sub> ...`` — one entrypoint that dispatches to Neo's existing tools.

WHY: the live status line shows the command a turn
runs, so every store lookup read ``cd <repo> && <venv>/bin/python
tools/neo_turn_store.py search ...``. The same operation now reads
``neo store search ...``. Nothing here re-implements a tool: each sub is a
row (tool path, interpreter) and the tool gets argv exactly as typed.

Contract:
  * stdlib only — dispatch never imports neo.* or opens state.db, so it runs
    the same under the service user and under an isolated turn account;
  * the CALLER'S cwd is kept (``detach`` anchors its job dir on cwd, and
    ``app --set-script walker.py`` names a file relative to where you are);
    every tool already resolves the repo from its own ``__file__``;
  * env passes through untouched (NEO_TURN_TOKEN included);
  * ``neo`` / ``neo help`` lists the subs; an unknown sub prints that list to
    stderr and exits 2; ``neo <sub> --help`` is the tool's own help.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

# interpreter kinds: "venv" = the app venv (NEO_PYTHON, else <repo>/.venv;
# falls back to python3 on a box/worktree without one), "python3" = system python as the tool's own
# docs spell it, "bash" = a shell script.
SUBS: dict[str, tuple[str, str, str]] = {
    # name: (tool path relative to repo, interpreter kind, one-line summary)
    "store":        ("tools/neo_turn_store.py", "venv",    "this turn's scoped task store (search/task/messages/whoami)"),
    "skill":        ("tools/skill.py",           "venv",    "read and write skills (read/list/save/delete)"),
    "detach":       ("tools/detach.py",          "python3", "run long work that survives the turn (launch/status/rearm)"),
    "remind":       ("tools/neo_remind.py",      "venv",    "reminders and timers (set/list/cancel)"),
    "pane":         ("tools/neo_pane.py",        "venv",    "your browser pane: one quick step, or `run`/`pilot` a sequence as a background job"),
    "vm":           ("tools/neo_vm.py",          "venv",    "your home VM (a browser on your own Mac): own tab, lease, pilot, handoff; for sites that wall the pane"),
    "bot":          ("tools/neo_bot.py",         "python3", "act on a bot (new-thread <slug>: fresh main chat thread)"),
    "continuation": ("tools/continuation.py",    "venv",    "register a self-wake for this thread"),
    "app":          ("tools/app_run.py",         "venv",    "run / script / grant an org app's automation"),
    "mail":         ("tools/neo_mail.py",        "python3", "your own mailbox, any provider (accounts/inbox/search/read)"),
    "calendar":     ("tools/neo_calendar.py",    "python3", "your own calendar, any provider (accounts/events)"),
    "device":       ("tools/neo_device.py",      "python3", "your desktop devices: list / restart-browser / reset-profile / relaunch / update"),
    "storage":      ("tools/neo_storage.py",     "venv",    "temporary files: settings, preview, clean (super admin)"),
    "promote":      ("tools/neo_promote.py",    "python3", "selfmod promotion gates (--check --task N posts the card)"),
    "drift":        ("tools/tree_drift.py",      "python3", "uncommitted drift in Neo's own repo"),
    "diag":         ("tools/neo_diag.sh",       "bash",    "read-only production health report"),
}


def _venv_python() -> str:
    env = (os.environ.get("NEO_PYTHON") or "").strip()
    if env:
        return env
    v = REPO / ".venv" / "bin" / "python"
    return str(v) if os.access(v, os.X_OK) else "python3"


def command_for(sub: str, args: list[str]) -> list[str]:
    """The exact argv ``neo <sub> <args>`` execs. KeyError for an unknown sub."""
    rel, kind, _ = SUBS[sub]
    tool = str(REPO / rel)
    if kind == "bash":
        return ["bash", tool, *args]
    interp = _venv_python() if kind == "venv" else "python3"
    return [interp, tool, *args]


def script_help(sub: str) -> str:
    """A shell tool's help: its leading comment block, minus the shebang."""
    lines = []
    for ln in (REPO / SUBS[sub][0]).read_text(errors="replace").splitlines()[1:]:
        if not ln.startswith("#"):
            break
        lines.append(ln[1:].removeprefix(" "))
    return f"usage: neo {sub}   (no options)\n\n" + "\n".join(lines).strip() + "\n"


def usage() -> str:
    w = max(len(s) for s in SUBS)
    rows = "\n".join(f"  neo {s:<{w}}  {SUBS[s][2]}" for s in SUBS)
    return ("usage: neo <command> [args...]   (neo <command> --help for its options)\n\n"
            f"{rows}\n")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("help", "-h", "--help"):
        sys.stdout.write(usage())
        return 0
    sub, rest = argv[0], argv[1:]
    if sub not in SUBS:
        sys.stderr.write(f"neo: unknown command {sub!r}\n\n{usage()}")
        return 2
    if SUBS[sub][1] == "bash" and any(x in ("-h", "--help") for x in rest):
        # The shell tools take no options, so they would RUN on --help (diag
        # would gather a whole report). Print the script's header instead.
        sys.stdout.write(script_help(sub))
        return 0
    cmd = command_for(sub, rest)
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        os.execvp(cmd[0], cmd)
    except OSError as e:
        sys.stderr.write(f"neo: could not run {cmd[0]}: {e}\n")
        return 127
    return 0  # pragma: no cover — exec does not return


if __name__ == "__main__":
    sys.exit(main())
