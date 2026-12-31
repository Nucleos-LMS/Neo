#!/usr/bin/env python3
"""Clone and push from a turn. The key stays in Neo's service.

    tools/app_push.py clone owner/repo DIR [--branch B]
    tools/app_push.py push  owner/repo BRANCH [--from REF] [--force]   (in the clone)

``push`` shows the person every commit and waits a little for the yes. When it
says "pending", a later yes still pushes: do not push again.
"""
from __future__ import annotations

import argparse
import base64
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from neo.core import turn_send  # noqa: E402


def _git(*args: str, cwd: str | None = None) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--app", default="github", help="the app that holds the connection")
    sub = ap.add_subparsers(dest="do", required=True)
    c = sub.add_parser("clone")
    c.add_argument("repo")
    c.add_argument("dir")
    c.add_argument("--branch")
    p = sub.add_parser("push")
    p.add_argument("repo")
    p.add_argument("branch")
    p.add_argument("--from", dest="ref", default="HEAD")
    p.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="neo-push-") as d:
            f = Path(d) / "commits.bundle"
            if a.do == "clone":
                got = turn_send.read("app.clone", {"slug": a.app, "repo": a.repo, "branch": a.branch})
                f.write_bytes(base64.b64decode(got["bundle_b64"]))
                _git("clone", "-q", "-b", got["branch"], str(f), a.dir)
                _git("fetch", "-q", "origin", cwd=a.dir)
                # Only a name: the address needs no key and has none.
                _git("remote", "set-url", "origin", f"https://github.com/{a.repo}.git", cwd=a.dir)
                print(f"{a.repo} {got['branch']} at {got['commit'][:12]} in {a.dir}")
                return 0
            ref = "refs/heads/neo-app-push"
            _git("update-ref", ref, _git("rev-parse", "--verify", f"{a.ref}^{{commit}}"))
            try:
                known = _git("for-each-ref", "--format=%(refname)", "refs/remotes/origin/HEAD",
                             "refs/remotes/origin/main", "refs/remotes/origin/master",
                             f"refs/remotes/origin/{a.branch}").split()
                _git("bundle", "create", "-q", str(f), ref, *[f"^{k}" for k in known])
            finally:
                _git("update-ref", "-d", ref)
            out = turn_send.send("app.push", {"slug": a.app, "repo": a.repo, "branch": a.branch,
                                              "force": a.force}, [f])
            print(f"pushed {out['commit'][:12]} to {out['repo']} {out['branch']}")
            return 0
    except (turn_send.NotSentYet, turn_send.ReadRefused) as e:
        print(e, file=sys.stderr)
        return 4 if getattr(e, "status", "") in ("pending", "sending") else 3
    except subprocess.CalledProcessError as e:
        print(e.stderr.strip() or str(e), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
