#!/usr/bin/env python3
"""Change Neo's own code from inside a turn.

    python3 <code folder>/tools/selfmod_submit.py start [folder]     # a private copy to edit
    python3 <code folder>/tools/selfmod_submit.py send <folder> --name <what-changed> \\
        --message "<what it fixes, one line>"                       # ask, then test and prepare
    python3 <code folder>/tools/selfmod_submit.py status <what-changed>

A turn cannot write Neo's code. ``send`` hands the Neo service the diff; the
person sees all of it and says yes; then the service tests it and posts the
Approve & ship card (neo/core/neo_change.py).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

CODE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CODE))
SKIP = {".git", ".venv", "node_modules", "__pycache__", ".neo-data", ".pytest_cache"}


def _git(folder: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null")
    p = subprocess.run(["git", "-c", "core.quotePath=true", "-c", "user.name=Neo",
                        "-c", "user.email=neo@localhost", "-C", str(folder), *args],
                       env=env, capture_output=True, text=True)
    if p.returncode:
        raise SystemExit(f"git {args[0]} failed: {p.stderr.strip()[:400]}")
    return p.stdout


def _skip(folder: str, names: list[str]) -> set[str]:
    out = {n for n in names if n in SKIP}
    for n in set(names) - out:
        p = os.path.join(folder, n)
        if os.path.islink(p) or not os.access(p, os.R_OK):
            out.add(n)      # a link, or something this account may not read
    return out


def start(folder: Path) -> int:
    if folder.exists():
        raise SystemExit(f"{folder} is there already: pick another folder, or go on in it")
    shutil.copytree(CODE, folder, ignore=_skip)
    _git(folder, "init", "-q")
    _git(folder, "add", "-A", "-f")
    _git(folder, "commit", "-q", "-m", "base")
    _git(folder, "tag", "neo-base")
    print(folder)
    return 0


def send(folder: Path, name: str, message: str) -> int:
    from neo.core import turn_send
    _git(folder, "add", "-A")
    patch = _git(folder, "diff", "--cached", "--no-color", "--no-ext-diff", "--no-textconv",
                 "--no-renames", "--src-prefix=a/", "--dst-prefix=b/", "neo-base")
    if not patch.strip():
        raise SystemExit("nothing changed in this folder")
    try:
        got = turn_send.send("neo.change", {"name": name, "message": message, "patch": patch})
    except turn_send.NotSentYet as e:
        print(f"Not started yet: {e}")
        return 3
    print(json.dumps(got, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="selfmod_submit.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("start")
    p.add_argument("folder", nargs="?", default="neo-change")
    p = sub.add_parser("send")
    p.add_argument("folder")
    p.add_argument("--name", required=True)
    p.add_argument("--message", required=True)
    p = sub.add_parser("status")
    p.add_argument("name")
    a = ap.parse_args(argv)
    if a.cmd == "start":
        return start(Path(a.folder).resolve())
    if a.cmd == "send":
        return send(Path(a.folder).resolve(), a.name, a.message)
    from neo.core import turn_send
    got = turn_send.read("neo.change_status", {"name": a.name})
    print(got.get("log") if got.get("found") else "no such change (or it is still waiting for the yes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
