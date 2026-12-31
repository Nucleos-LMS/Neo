"""Settings, updates and the server address are changed only from Neo's own
small windows: the main window shows a website."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

DESKTOP = Path(__file__).resolve().parents[3] / "desktop"
NODE = shutil.which("node")
WINDOW_OF = {"config": "settingsWindow", "bridge": "settingsWindow", "update": "settingsWindow",
             "oldcopies": "oldCopiesWindow", "which": "whichWindow"}


@pytest.mark.skipif(NODE is None, reason="node not available")
def test_own_window_node_suite():
    r = subprocess.run([NODE, "--test", str(DESKTOP / "test" / "own_window.test.js")],
                       capture_output=True, text=True, timeout=60, cwd=str(DESKTOP))
    assert r.returncode == 0 and re.search(r"# pass 3\b", r.stdout), r.stdout[-3000:] + r.stderr[-1000:]


def test_every_command_names_the_window_it_belongs_to():
    main = (DESKTOP / "main.js").read_text()
    seen = re.findall(r"ipcMain\.(?:handle|on)\('([^']+)',\s*(fromWindow\(\(\) => (\w+),)?", main)
    assert len(seen) >= 13 and len(seen) == len(re.findall(r"ipcMain\.(?:handle|on)\(", main))
    for name, _, window in seen:
        if name == "device:this":       # judges its caller itself (test_desktop_neo_bundle.py)
            continue
        assert window == WINDOW_OF[name.split(":")[0]], name
    for window in set(WINDOW_OF.values()):
        assert f"stayOnOwnPage({window});" in main, window
    assert "own_window.js" in json.loads((DESKTOP / "package.json").read_text())["build"]["files"]
