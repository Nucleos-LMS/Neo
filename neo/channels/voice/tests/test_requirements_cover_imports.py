"""Every third-party package the voice channel imports at module load must be
declared in neo/channels/voice/requirements.txt.

The voice venv is built from that file alone, so an import it does not cover
(twilio, once: pipecat-ai 1.19 dropped its 'twilio' extra) only shows up as the
phone agent failing to start on a fresh install. Pure file reading, no network.
"""
from __future__ import annotations

import ast
import re
import sys
from importlib import metadata
from pathlib import Path

VOICE = Path(__file__).resolve().parent.parent
REQ = VOICE / "requirements.txt"


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _declared() -> set[str]:
    out = set()
    for line in REQ.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        m = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", line)
        if m:
            out.add(_norm(m.group(0)))
    return out


def _module_level_roots() -> dict[str, str]:
    roots: dict[str, str] = {}
    for py in sorted(VOICE.glob("*.py")):
        if py.name == "conftest.py":
            continue
        for node in ast.parse(py.read_text()).body:
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            for n in names:
                root = n.split(".")[0]
                if root not in sys.stdlib_module_names and root not in ("neo", "__future__"):
                    roots.setdefault(root, py.name)
    return roots


def test_every_module_level_third_party_import_is_in_requirements():
    declared = _declared()
    dists = metadata.packages_distributions()
    missing = []
    for root, where in _module_level_roots().items():
        candidates = {_norm(d) for d in dists.get(root, [])} | {_norm(root)}
        if not candidates & declared:
            missing.append(f"{root} (imported in {where})")
    assert not missing, f"not in voice/requirements.txt: {missing}"
