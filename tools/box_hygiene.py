#!/usr/bin/env python3
"""Keep the box from filling up — and say so before it does.

On a full disk a turn's shell dies with ENOSPC, git cannot write, and approved
updates fail their tests. What fills it is mostly not data: caches nobody
clears, /tmp (swept only at boot), and per-thread workspaces accumulating
regenerable venvs and clones. This module owns the recurring part of that:

  * ``disk_status``      — free space + a LOW flag (reported by /healthz);
  * ``sweep_tmp``        — this user's /tmp entries older than N days, except
                           live runtime dirs (claude-*, echo-selfmod*, …);
  * ``sweep_workspaces`` — inside thread workspaces idle for N days, remove
                           REGENERABLE things only: venvs, node_modules,
                           __pycache__, dist; and repo clones that are clean
                           AND fully pushed. Never attachments, transcripts
                           or notes — those are the thread's memory.

Run from the 15-minute monitor (anti_pattern_monitor) as the service user;
also a CLI: ``python3 tools/box_hygiene.py [--dry-run] [--json]``.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # neo.core.paths
from neo.core import paths  # noqa: E402  (stdlib-only)
from neo.core.storage_files import delete_tree  # noqa: E402  (stdlib-only)


def _env_get(name, default=None, environ=None):
    """NEO_<x> first, legacy ECHO_<x> second (stdlib copy of neo.core.config.env_get)."""
    e = os.environ if environ is None else environ
    b = name[4:] if name.startswith("NEO_") else name[5:] if name.startswith("ECHO_") else name
    return e["NEO_" + b] if "NEO_" + b in e else e.get("ECHO_" + b, default)

REPO = paths.deployed_repo()  # NEO_HOME
WORKSPACES = paths.workspace_base()
LOW_PCT = float(_env_get("NEO_DISK_LOW_PCT", "10"))
LOW_GB = float(_env_get("NEO_DISK_LOW_GB", "3"))

# /tmp entries that are somebody's live runtime, never ours to sweep.
TMP_KEEP_PREFIXES = ("claude-", "echo-selfmod", "neo-sessions", "systemd-private-",
                     "tmux-", "snap-private-tmp", ".X", "echo-promote-catchup")
# Regenerable directories inside a workspace (by name).
REGENERABLE_DIRS = {"node_modules", "__pycache__", ".pytest_cache", "dist", ".venv", ".chartenv",
                    ".mypy_cache", ".ruff_cache", "build"}
# The thread's memory: never touched, whatever their age.
PROTECTED = {"attachments", "slack_attachments", "NOTES.md", "CLAUDE.md", "patches"}


def disk_status(path: Path | str = "/") -> dict:
    u = shutil.disk_usage(str(path))
    free_gb = round(u.free / 1e9, 2)
    pct_free = round(100.0 * u.free / u.total, 1) if u.total else 0.0
    return {"disk_free_gb": free_gb, "disk_pct_free": pct_free,
            "disk_low": bool(pct_free < LOW_PCT or free_gb < LOW_GB)}


def _is_venv(p: Path) -> bool:
    return (p / "pyvenv.cfg").exists()


def _clean_and_pushed(repo: Path) -> bool:
    """A clone we may delete: nothing uncommitted, nothing unpushed."""
    try:
        st = subprocess.run(["git", "status", "--porcelain"], cwd=str(repo),
                            capture_output=True, text=True, timeout=60)
        if st.returncode != 0 or st.stdout.strip():
            return False
        un = subprocess.run(["git", "log", "--oneline", "@{u}.."], cwd=str(repo),
                            capture_output=True, text=True, timeout=60)
        # No upstream at all → we cannot prove it is pushed → keep.
        return un.returncode == 0 and not un.stdout.strip()
    except Exception:  # noqa: BLE001
        return False


def _rm(p: Path, dry: bool) -> int:
    size = 0
    try:
        for f in p.rglob("*"):
            try:
                if f.is_file() and not f.is_symlink():
                    size += f.stat().st_size
            except OSError:
                pass
    except OSError:   # a path too long to read: the size is a low guess
        pass
    if not dry:
        delete_tree(p)
    return size


def sweep_tmp(tmp: Path | str = "/tmp", *, max_age_days: float = 2, dry: bool = False) -> dict:
    tmp = Path(tmp)
    me = os.geteuid()
    cutoff = time.time() - max_age_days * 86400
    removed, kept, freed = [], [], 0
    for p in tmp.iterdir():
        try:
            st = p.lstat()
        except OSError:
            continue
        if st.st_uid != me or st.st_mtime > cutoff or p.name.startswith(TMP_KEEP_PREFIXES):
            kept.append(p.name)
            continue
        freed += _rm(p, dry) if p.is_dir() and not p.is_symlink() else st.st_size
        if not dry and not p.is_dir():
            try:
                p.unlink()
            except OSError:
                pass
        removed.append(p.name)
    return {"removed": removed, "kept": len(kept), "freed_mb": round(freed / 1e6, 1)}


def sweep_workspaces(base: Path | str = WORKSPACES, *, idle_days: float = 14,
                     dry: bool = False) -> dict:
    base = Path(base)
    if not base.is_dir():
        return {"removed": [], "freed_mb": 0.0, "swept": 0}
    cutoff = time.time() - idle_days * 86400
    removed, freed, swept = [], 0, 0
    for ws in base.iterdir():
        try:
            if not ws.is_dir() or ws.lstat().st_mtime > cutoff:
                continue
        except OSError:
            continue
        swept += 1
        for p in list(ws.rglob("*")):
            try:
                if not p.is_dir() or p.is_symlink():
                    continue
                rel = p.relative_to(ws).parts
                if rel and rel[0] in PROTECTED:
                    continue
                if p.name in REGENERABLE_DIRS or _is_venv(p):
                    freed += _rm(p, dry)
                    removed.append(str(p.relative_to(base)))
                elif (p / ".git").is_dir() and _clean_and_pushed(p):
                    freed += _rm(p, dry)
                    removed.append(str(p.relative_to(base)) + " (clean, pushed clone)")
            except OSError:
                continue
    return {"removed": removed, "freed_mb": round(freed / 1e6, 1), "swept": swept}


def sweep_promotion_tmp(tmp: Path | str = "/tmp", *, max_age_hours: float = 12, dry: bool = False) -> dict:
    """Gate worktrees a crashed promotion left behind (echo-promote-*-<pid>)."""
    tmp = Path(tmp)
    cutoff = time.time() - max_age_hours * 3600
    removed = []
    for p in tmp.glob("echo-promote-*"):
        try:
            if p.is_dir() and p.lstat().st_mtime < cutoff:
                if not dry:
                    subprocess.run(["git", "worktree", "remove", "--force", str(p)],
                                   cwd=str(REPO), capture_output=True, timeout=60)
                    delete_tree(p)
                removed.append(p.name)
        except OSError:
            continue
    return {"removed": removed}


def run(*, dry: bool = False) -> dict:
    out = {"disk_before": disk_status("/")}
    out["tmp"] = sweep_tmp(dry=dry)
    out["promotion_tmp"] = sweep_promotion_tmp(dry=dry)
    out["workspaces"] = sweep_workspaces(dry=dry)
    out["disk_after"] = disk_status("/")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    out = run(dry=a.dry_run)
    if a.json:
        print(json.dumps(out, indent=2))
    else:
        d = out["disk_after"]
        print(f"disk: {d['disk_free_gb']} GB free ({d['disk_pct_free']}%){' LOW' if d['disk_low'] else ''}")
        print(f"tmp: removed {len(out['tmp']['removed'])} ({out['tmp']['freed_mb']} MB); "
              f"workspaces: swept {out['workspaces']['swept']}, removed {len(out['workspaces']['removed'])} "
              f"({out['workspaces']['freed_mb']} MB); promotion tmp: {len(out['promotion_tmp']['removed'])}")
    return 2 if out["disk_after"]["disk_low"] else 0


if __name__ == "__main__":
    sys.exit(main())
