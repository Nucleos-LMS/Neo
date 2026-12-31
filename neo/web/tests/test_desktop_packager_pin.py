"""The desktop build uses exactly the tools desktop/package-lock.json locks.

The packager writes Neo.exe's icon and details, so a different version of it (or
of anything it needs) on another machine could build a different app.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SCRIPT = (REPO / "tools" / "publish_desktop.sh").read_text()
PKG = json.loads((REPO / "desktop" / "package.json").read_text())
LOCK = json.loads((REPO / "desktop" / "package-lock.json").read_text())["packages"]
NAME = "@electron/packager"


def test_package_json_and_lock_pin_the_same_exact_version():
    pin = PKG["devDependencies"][NAME]
    assert re.fullmatch(r"\d+\.\d+\.\d+", pin), pin
    assert LOCK[""]["devDependencies"] == PKG["devDependencies"]
    entry = LOCK[f"node_modules/{NAME}"]
    assert entry["version"] == pin and entry["integrity"].startswith("sha512-")


def test_everything_the_packager_needs_is_locked():
    """npm resolves a dependency from the nearest node_modules upwards."""
    def find(owner: str, dep: str) -> str | None:
        while True:
            key = f"{owner}/node_modules/{dep}" if owner else f"node_modules/{dep}"
            if key in LOCK:
                return key
            if not owner:
                return None
            owner = owner.rpartition("node_modules/")[0].rstrip("/")

    todo, seen = [f"node_modules/{NAME}"], set()
    while todo:
        key = todo.pop()
        if key in seen:
            continue
        seen.add(key)
        assert LOCK[key].get("integrity"), key
        for dep in LOCK[key].get("dependencies", {}):
            hit = find(key, dep)
            assert hit, f"{key} needs {dep}, which the lock lacks"
            todo.append(hit)
    assert len(seen) > 50


def test_the_script_always_names_the_pinned_version():
    """Every package step runs the copy `npm ci` installed from the lock."""
    assert not [ln for ln in SCRIPT.splitlines()
                if "npx --yes" in ln and not ln.lstrip().startswith("#")]
    calls = [ln for ln in SCRIPT.splitlines() if "--platform=" in ln]
    assert len(calls) == 3
    for ln in calls:
        assert ln.lstrip().startswith(
            f'node "$BUILD_TOOLS/node_modules/{NAME}/bin/electron-packager.js" . '), ln
        assert '--electron-version="$ELECTRON_VER"' in ln, ln
    sed = re.search(r"PACKAGER_VER=\$\((sed .*) \"\$DESK/package.json\"\)", SCRIPT).group(1)
    out = subprocess.run(["bash", "-c", f"{sed} {REPO / 'desktop' / 'package.json'}"],
                         capture_output=True, text=True, check=True).stdout.strip()
    assert out == PKG["devDependencies"][NAME]
