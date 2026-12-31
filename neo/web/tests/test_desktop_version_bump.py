"""A desktop change ships only with a version bump.

The keep-awake fix changed desktop/ but never
bumped desktop/package.json, so publish_desktop.sh had nothing newer to
publish and both Macs stayed on 0.9.4 with displays that sleep and draw no
frames. The installed apps only update when the manifest VERSION is newer,
so a shipped-file change without a bump never reaches a single Mac.

This check: find the commit that introduced the current package.json
version (the last release point) and fail if any SHIPPED desktop file
(package.json ``build.files`` plus package.json itself, the lockfile and
vendor/) changed after it.
"""
from __future__ import annotations

import fnmatch
import json
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
DESK = REPO / "desktop"


def _git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(REPO), *args], check=True,
                          capture_output=True, text=True).stdout


def _shipped(rel: str, patterns: list[str]) -> bool:
    name = rel[len("desktop/"):]
    if name in ("package.json", "package-lock.json"):
        return True
    return any(fnmatch.fnmatch(name, p) or (p.endswith("/**") and name.startswith(p[:-2]))
               for p in patterns)


def test_shipped_desktop_changes_carry_a_version_bump():
    try:
        _git("rev-parse", "HEAD")
    except Exception:  # noqa: BLE001
        pytest.skip("no git history here")
    if _git("rev-parse", "--is-shallow-repository").strip() == "true":
        pytest.skip("shallow clone: release history unavailable")
    pkg = json.loads((DESK / "package.json").read_text())
    ver = pkg["version"]
    patterns = list((pkg.get("build") or {}).get("files") or [])
    # The commit that put the current version string into package.json.
    intro = _git("log", "-1", "--format=%H", "-G", rf'"version": "{ver}"',
                 "--", "desktop/package.json").strip()
    if not intro:
        # Bumped in the working tree, not committed yet: that IS the bump.
        head_ver = json.loads(_git("show", "HEAD:desktop/package.json"))["version"]
        assert head_ver != ver, f"no commit introduced version {ver}"
        return
    # Against the working tree, so an uncommitted change counts too.
    changed = [p for p in _git("diff", "--name-only", intro, "--", "desktop/").split()
               if _shipped(p, patterns)]
    assert not changed, (
        f"desktop/ shipped files changed since {ver} was cut ({intro[:8]}) but "
        f"desktop/package.json still says {ver}: bump it so publish_desktop.sh "
        f"ships them. Changed: {changed}")


def test_shipped_matcher():
    pats = ["main.js", "vendor/**"]
    assert _shipped("desktop/main.js", pats)
    assert _shipped("desktop/vendor/x/y.js", pats)
    assert _shipped("desktop/package-lock.json", pats)
    assert not _shipped("desktop/test/keep_awake.test.js", pats)
    assert not _shipped("desktop/README.md", pats)
