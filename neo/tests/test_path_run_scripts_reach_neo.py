"""Scripts run BY PATH (tools/*.py, neo/core/hooks/*.py, the integration
smoke) get only their own directory on sys.path. They used to reach the
package through a shim directory that appended the repo root as a side
effect; once their imports became ``neo.*`` and the shims went, every one that
put only that shim directory on sys.path died with ``No module named 'neo'``
-- a prod hook and two timers among them (found before shipping).
The shim directories are gone, so no path-run script may name one on
sys.path, and each one that imports ``neo`` at module level must load.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

# The retired runtime-home directory names, spelled in pieces so this file
# does not itself trip the legacy-name scan.
_LEGACY_DIRS = ("slack" + "bot", "vul" + "can")
_LEGACY_ON_PATH = re.compile(
    r"sys\.path.*\b(" + "|".join(_LEGACY_DIRS) + r")\b", re.I)


def _path_run_files():
    out = subprocess.run(
        ["git", "ls-files", "tools/*.py", "tools/**/*.py",
         "neo/core/hooks/*.py", "neo/tests/integration/*.py"],
        cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    return [ROOT / p for p in out if (ROOT / p).exists()]


def test_no_path_run_script_puts_a_legacy_dir_on_the_path():
    offenders = []
    for f in _path_run_files():
        src = f.read_text(encoding="utf-8", errors="replace")
        for n, line in enumerate(src.splitlines(), 1):
            if _LEGACY_ON_PATH.search(line):
                offenders.append(f"{f.relative_to(ROOT)}:{n}")
    assert offenders == [], offenders


# Scripts whose neo.* imports run at module level: load each the way a
# path-run does (only its own directory on sys.path, cwd elsewhere) without
# running its __main__ block.
TOP_LEVEL = [
    "tools/skill.py",
    "tools/readai_sync.py",
    "tools/backfill_task_cost.py",
    "neo/core/hooks/pretooluse_shared_post.py",
]


@pytest.mark.parametrize("rel", TOP_LEVEL)
def test_a_path_run_script_imports_neo(rel, tmp_path):
    script = ROOT / rel
    probe = (
        "import runpy, sys\n"
        f"sys.path[0] = {str(script.parent)!r}\n"
        f"runpy.run_path({str(script)!r}, run_name='__probe__')\n"
    )
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
           "NEO_STATE_DB": str(tmp_path / "state.db"),
           "WORKSPACE_BASE": str(tmp_path / "ws")}
    r = subprocess.run([sys.executable, "-c", probe], cwd=tmp_path, env=env,
                       capture_output=True, text=True, timeout=120)
    assert "No module named 'neo'" not in r.stderr, r.stderr[-2000:]
    assert r.returncode == 0, r.stderr[-2000:]
