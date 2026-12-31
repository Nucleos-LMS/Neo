"""Desktop keep-awake: hold 'prevent-display-sleep' while a CDP
client (pane viewer, automation) is attached to the bridge.

WHY. On Avery's MacBook Air the bridge Chrome drew no frames:
captureScreenshot timed out and rAF never fired, because the display was
asleep. The pane viewer hung on "Opening <host>...". The desktop app now
keeps the display awake while Neo has a session attached and releases it
when the last one detaches (plus a 2 h per-hold safety timeout).

The refcount/gate tests are node:test files in desktop/test/; this wrapper
runs them under the repo's pytest gate. Also checks that every local module
the packaged app requires is listed in package.json build.files: a missing
entry crashes the packaged app at launch, which would also kill the remote
update path (update_now) - a release blocker.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
DESKTOP = REPO / "desktop"
NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="node not available")
def test_keep_awake_node_suite():
    r = subprocess.run(
        [NODE, "--test", str(DESKTOP / "test" / "keep_awake.test.js")],
        capture_output=True, text=True, timeout=120, cwd=str(DESKTOP),
    )
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-4000:]
    assert re.search(r"# pass (\d+)", r.stdout)
    assert int(re.search(r"# pass (\d+)", r.stdout).group(1)) >= 12
    assert re.search(r"# fail 0", r.stdout)


def test_every_local_require_is_packaged():
    pkg = json.loads((DESKTOP / "package.json").read_text())
    files = set(pkg["build"]["files"])
    missing = []
    for name in files:
        if not name.endswith(".js"):
            continue
        src = (DESKTOP / name).read_text()
        for mod in re.findall(r"require\(\s*['\"]\./([\w./-]+?)(?:\.js)?['\"]\s*\)", src):
            if f"{mod}.js" not in files and mod not in files:
                missing.append(f"{name} -> ./{mod}")
    assert not missing, f"required but not in build.files: {missing}"
    assert "keep_awake.js" in files


def test_main_wires_the_blocker_to_bridge_sessions():
    main = (DESKTOP / "main.js").read_text()
    assert "powerSaveBlocker" in main
    assert re.search(r"bridge\.on\(\s*'cdp-session'", main)
    bridge = (DESKTOP / "bridge.js").read_text()
    assert re.search(r"gate\.on\(\s*'session'", bridge)
    assert "this.emit('cdp-session'" in bridge
