#!/usr/bin/env python3
"""Report uncommitted drift in Neo's own repo.

WHY THIS EXISTS. Neo edits its own code. Nothing in the product ever
committed those edits, so a self-fix lived only on the box's disk until a
human noticed. Once, prod was found running 91 modified tracked
files and 276 untracked ones on top of a 2-day-old commit — the promotion
that day would have destroyed ~400 lines of it, and a tracked
``storage.db`` would have rolled the live database back. It is also
why "we fixed that before" fixes kept disappearing: the fix was real, it just
never became a commit, and the next checkout removed it.

This makes the drift LOUD instead of silent. It is a reporter, not a fixer:
it never writes to the repo.

Exit codes:  0 = clean   1 = drift found   2 = could not tell (not a repo, no git)

Runtime state is ignored by design (``.gitignore`` covers the databases and
the desktop/device JSONs); this only counts things a human authored.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path


def _env_get(name, default=None, environ=None):
    """NEO_<x> first, legacy ECHO_<x> second (stdlib copy of neo.core.config.env_get)."""
    e = os.environ if environ is None else environ
    b = name[4:] if name.startswith("NEO_") else name[5:] if name.startswith("ECHO_") else name
    return e["NEO_" + b] if "NEO_" + b in e else e.get("ECHO_" + b, default)

REPO = Path(__file__).resolve().parents[1]

# Branches a DEPLOYED box may legitimately sit on. Anything else means this
# checkout is running code nobody promoted — which is how prod ended up
# serving an unmerged selfmod branch for days, silently missing
# 17 commits. Override for a fork with a different trunk name.
def _deploy_branch_default(repo) -> str:
    """Stdlib copy of neo.core.config.deploy_branch: env,
    else <repo>/deploy/DEPLOY_BRANCH, else "main"."""
    import re as _re
    v = (_env_get("NEO_DEPLOY_BRANCH") or "").strip()
    if v:
        return v
    try:
        line = (Path(repo) / "deploy" / "DEPLOY_BRANCH").read_text(encoding="utf-8").splitlines()[0].strip()
        if _re.fullmatch(r"[A-Za-z0-9._/-]{1,200}", line) and ".." not in line:
            return line
    except (OSError, IndexError):
        pass
    return "main"


DEPLOY_BRANCHES = tuple(dict.fromkeys(
    b.strip() for b in (
        (_env_get("NEO_DEPLOY_BRANCHES") or "").strip()
        or f"{_deploy_branch_default(REPO)},main"
    ).split(",") if b.strip()
))

# Extensions that represent authored code/config — the stuff that must be
# committed. Everything else (logs, images, build output) is noise here.
CODE_SUFFIXES = {
    ".py", ".ts", ".tsx", ".js", ".mjs", ".jsx", ".css", ".html", ".md",
    ".sh", ".service", ".timer", ".json", ".yaml", ".yml", ".toml", ".sql",
}


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(REPO), *args],
        capture_output=True, text=True, check=True,
    ).stdout


def collect() -> dict:
    """Split `git status --porcelain` into modified-tracked vs untracked-code."""
    out = _git("status", "--porcelain")
    modified: list[str] = []
    untracked: list[str] = []
    for line in out.splitlines():
        if len(line) < 4:
            continue
        code, path = line[:2], line[3:].strip()
        if path.startswith('"') and path.endswith('"'):
            path = path[1:-1]
        if code == "??":
            if Path(path).suffix in CODE_SUFFIXES:
                untracked.append(path)
        elif "M" in code or "D" in code or "A" in code or "R" in code:
            modified.append(path)
    branch = _git("rev-parse", "--abbrev-ref", "HEAD").strip()
    # A *.py directly at the repo root that git does not track (untracked OR
    # ignored — the ignored ones are the trap, invisible to the count above) is a
    # shadow hazard: once any alias stub has put the root on sys.path, a bare
    # `import x` can resolve that file ahead of neo/*/x.py.
    # Seen once: 39 stale months-old copies of the voice modules sat there, ignored
    # by git and therefore invisible to the untracked count above, and the
    # voice service came up on the old bg_task_runner after a restart.
    top = Path(_git("rev-parse", "--show-toplevel").strip())
    tracked = set(_git("ls-files", "--", "*.py").split())
    loose = sorted(p.name for p in top.glob("*.py")
                   if p.is_file() and p.name not in tracked)
    return {
        "branch": branch,
        "head": _git("rev-parse", "--short", "HEAD").strip(),
        "modified_tracked": sorted(modified),
        "untracked_code": sorted(untracked),
        "loose_root_modules": loose,
        "unexpected_branch": branch not in DEPLOY_BRANCHES,
        "behind": _behind_count(branch),
    }


def _behind_count(branch: str) -> int | None:
    """How many commits this checkout is missing from its upstream deploy
    branch, or None if that can't be told.

    Being ON the right branch is not enough: prod sat on a
    stale, already-merged selfmod branch and was quietly running an August
    snapshot — 17 commits behind, including verified fixes.
    """
    try:
        for target in DEPLOY_BRANCHES:
            out = _git("rev-list", "--count", f"HEAD..origin/{target}").strip()
            if out.isdigit():
                return int(out)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--quiet", action="store_true",
                    help="print nothing when clean (for smoke steps)")
    ap.add_argument("--deployed", action="store_true",
                    help="this box SERVES traffic: being on a non-deploy "
                         "branch counts as drift (implied by VULCAN_ENV=prod)")
    args = ap.parse_args()

    try:
        info = collect()
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        print(f"tree_drift: cannot determine drift ({e})", file=sys.stderr)
        return 2

    n_mod = len(info["modified_tracked"])
    n_untracked = len(info["untracked_code"])
    # A DEVELOPER on a feature branch is not drifting — that is the job. Only
    # a box that SERVES traffic has no business on an unpromoted branch. Left
    # unscoped, this reported drift for every normal feature branch, which is
    # how a drift reporter teaches people to ignore it. Same prod-only scoping
    # as the boot guard in neo/web/app.py.
    deployed = args.deployed or os.environ.get("VULCAN_ENV") == "prod"
    info["deployed"] = deployed
    wrong_branch = bool(info["unexpected_branch"] and deployed)
    n_loose = len(info.get("loose_root_modules") or [])
    info["drift"] = bool(n_mod or n_untracked or wrong_branch or n_loose)

    if args.json:
        print(json.dumps(info, indent=2))
        return 1 if info["drift"] else 0

    if not info["drift"]:
        if not args.quiet:
            print(f"tree_drift: clean ({info['branch']} @ {info['head']})")
        return 0
    if n_loose:
        print(f"tree_drift: SHADOW HAZARD — {n_loose} loose module(s) at the repo "
              "root: " + ", ".join(info["loose_root_modules"][:8])
              + (" …" if n_loose > 8 else ""))
        print("  A *.py at the repo root can outrank neo/ for a bare "
              "import once a stub has put the root on sys.path (seen once: the "
              "voice service came up on an old copy of bg_task_runner).")
        print("  Fix: move it out of the tree (nothing legitimate lives at the root).")
        if not (n_mod or n_untracked or wrong_branch):
            return 1
        print()

    if info["unexpected_branch"] and not deployed and not args.quiet:
        # informational only: a feature branch on a dev box is normal
        print(f"tree_drift: note — on '{info['branch']}' (not a deploy "
              f"branch). Fine on a dev box; would be drift on a served one.")
    if wrong_branch:
        print(f"tree_drift: DRIFT — this box is on '{info['branch']}', not a "
              f"deploy branch ({', '.join(DEPLOY_BRANCHES)}).")
        print("  It is running code nobody promoted. That is how prod served "
              "an unmerged branch for days while missing 17 commits.")
        if info["behind"]:
            print(f"  It is also {info['behind']} commit(s) behind the deploy "
                  "branch.")
        print("  Fix: land the work on a deploy branch, then:")
        print(f"    git checkout {DEPLOY_BRANCHES[0]} && git merge --ff-only "
              f"origin/{DEPLOY_BRANCHES[0]}")
        if not (n_mod or n_untracked):
            return 1
        print()
    print(f"tree_drift: DRIFT on {info['branch']} @ {info['head']} — "
          f"{n_mod} modified tracked, {n_untracked} untracked code file(s).")
    print("  These edits exist ONLY on this box. The next `git checkout` "
          "deletes them. Commit them on a branch and push:")
    print("    git checkout -b selfmod/<what-you-changed>")
    print("    git add -A && git commit && git push -u origin HEAD")
    for p in info["modified_tracked"][:15]:
        print(f"    M  {p}")
    if n_mod > 15:
        print(f"    ... and {n_mod - 15} more modified")
    for p in info["untracked_code"][:10]:
        print(f"    ?? {p}")
    if n_untracked > 10:
        print(f"    ... and {n_untracked - 10} more untracked")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
