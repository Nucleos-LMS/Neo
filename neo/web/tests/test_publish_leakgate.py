"""The leak gate on client-app publish/install paths (workstream G, swarm 3).

tools/publish_desktop.sh and mac/setup.sh ship code to users' machines, so
both run tools/leakgate.sh (-> tools/neo_leakcheck.py) over what they ship and
REFUSE on a blocking hit. Each test builds a throwaway copy of the scripts in
tmp_path and plants a value there; nothing touches the real tree.

Planted values are ASSEMBLED AT RUNTIME (and the roster names are fiction) so
this file carries no literal the gate would flag.
"""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
TOOLS = REPO_ROOT / "tools"
for p in (str(REPO_ROOT), str(TOOLS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import neo_leakcheck as lc  # noqa: E402

ROSTER_TEXT = "person: Alex Example\ndomain: example-org.test.io\n"
# assembled so the source holds no rostered/phone literal
PLANTED_DOMAIN = "api." + "example-org" + ".test.io"
PLANTED_PHONE = "+1" + "413" + "7654321"
FICTION_PHONE = "+1" + "202" + "5550123"


def _sandbox(tmp_path: Path) -> Path:
    """A minimal checkout: tools/{leakgate.sh,neo_leakcheck.py,publish_desktop.sh},
    a clean desktop/ and mac/. No neo/release, so no allowlist and no default
    roster leak in from the real tree."""
    root = tmp_path / "repo"
    (root / "tools").mkdir(parents=True)
    for name in ("leakgate.sh", "neo_leakcheck.py", "publish_desktop.sh"):
        shutil.copy2(TOOLS / name, root / "tools" / name)
    desk = root / "desktop"
    desk.mkdir()
    (desk / "package.json").write_text('{"name": "neo-desktop", "version": "0.0.1"}\n')
    (desk / "main.js").write_text("// tray app\nconst base = cfg.serverBase || '';\n")
    mac = root / "mac"
    mac.mkdir()
    shutil.copy2(REPO_ROOT / "mac" / "setup.sh", mac / "setup.sh")
    (mac / "imessage_bridge.py").write_text('URL = os.environ["NEO_VPS_URL"]\n')
    roster = tmp_path / "roster.txt"
    roster.write_text(ROSTER_TEXT)
    return root


def _env(tmp_path: Path, roster: bool = True, **extra) -> dict:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path),
           "LANG": "C.UTF-8"}
    if roster:
        env[lc.ROSTER_ENV] = str(tmp_path / "roster.txt")
    env.update(extra)
    return env


def _run(cmd, env, cwd=None):
    return subprocess.run(cmd, env=env, cwd=cwd, capture_output=True, text=True,
                          timeout=60, stdin=subprocess.DEVNULL)


# ---------------------------------------------------------------- leakgate.sh

def test_leakgate_clean_tree_passes(tmp_path):
    root = _sandbox(tmp_path)
    r = _run(["bash", str(root / "tools/leakgate.sh"), "--require-roster",
              str(root / "desktop")], _env(tmp_path))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "LEAK GATE: clean" in r.stdout


def test_leakgate_planted_domain_refuses(tmp_path):
    root = _sandbox(tmp_path)
    (root / "desktop" / "server.js").write_text(f"const BASE = 'https://{PLANTED_DOMAIN}';\n")
    r = _run(["bash", str(root / "tools/leakgate.sh"), "--require-roster",
              str(root / "desktop")], _env(tmp_path))
    assert r.returncode == 1, r.stdout + r.stderr
    assert "LEAK GATE REFUSED" in r.stderr
    assert "server.js" in r.stderr  # names the file that would have shipped


def test_leakgate_planted_phone_refuses_without_roster(tmp_path):
    # generic shapes run even when no names are known
    root = _sandbox(tmp_path)
    (root / "desktop" / "config.js").write_text(f"const OWNER = '{PLANTED_PHONE}';\n")
    r = _run(["bash", str(root / "tools/leakgate.sh"), str(root / "desktop")],
             _env(tmp_path, roster=False))
    assert r.returncode == 1, r.stdout + r.stderr
    assert "LEAK GATE REFUSED" in r.stderr


def test_leakgate_fiction_phone_range_is_not_a_leak(tmp_path):
    root = _sandbox(tmp_path)
    (root / "desktop" / "config.js").write_text(f"// e.g. '{FICTION_PHONE}'\nconst X = '{FICTION_PHONE}';\n")
    r = _run(["bash", str(root / "tools/leakgate.sh"), "--require-roster",
              str(root / "desktop")], _env(tmp_path))
    assert r.returncode == 0, r.stdout + r.stderr


def test_leakgate_require_roster_refuses_without_one(tmp_path):
    root = _sandbox(tmp_path)
    r = _run(["bash", str(root / "tools/leakgate.sh"), "--require-roster",
              str(root / "desktop")], _env(tmp_path, roster=False))
    assert r.returncode == 2, r.stdout + r.stderr
    assert "NEO_LEAK_ROSTER" in r.stderr
    # the explicit, deliberate exception
    r = _run(["bash", str(root / "tools/leakgate.sh"), "--require-roster",
              str(root / "desktop")], _env(tmp_path, roster=False, NEO_LEAK_ALLOW_NO_ROSTER="1"))
    assert r.returncode == 0, r.stdout + r.stderr


def test_leakgate_exclude_skips_local_state(tmp_path):
    root = _sandbox(tmp_path)
    (root / "desktop" / "dist").mkdir()
    (root / "desktop" / "dist" / "bundle.js").write_text(f"x='{PLANTED_DOMAIN}'\n")
    args = ["bash", str(root / "tools/leakgate.sh"), "--require-roster", str(root / "desktop")]
    assert _run(args, _env(tmp_path)).returncode == 1
    assert _run(args + ["--exclude", "dist/**"], _env(tmp_path)).returncode == 0


# ---------------------------------------------------------------- publish_desktop.sh

def test_publish_desktop_gate_only_passes_clean_tree(tmp_path):
    root = _sandbox(tmp_path)
    r = _run(["bash", str(root / "tools/publish_desktop.sh"), "--gate-only"], _env(tmp_path))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "LEAK GATE: clean" in r.stdout


def test_publish_desktop_refuses_planted_literal_before_building(tmp_path):
    root = _sandbox(tmp_path)
    (root / "desktop" / "bridge.js").write_text(f"const HOST = '{PLANTED_DOMAIN}';\n")
    # no --gate-only: a refusal must stop it before node/packager/stamping run
    data = tmp_path / "data"
    r = _run(["bash", str(root / "tools/publish_desktop.sh")], _env(tmp_path, NEO_DATA=str(data)))
    assert r.returncode == 1, r.stdout + r.stderr
    assert "REFUSED by the leak gate" in r.stderr
    assert not (root / "desktop" / "server-default.json").exists()
    assert not (data / "static" / "desktop").exists()  # nothing published


def test_publish_desktop_refuses_without_roster(tmp_path):
    root = _sandbox(tmp_path)
    r = _run(["bash", str(root / "tools/publish_desktop.sh"), "--gate-only"],
             _env(tmp_path, roster=False))
    assert r.returncode == 1, r.stdout + r.stderr
    assert "REFUSED by the leak gate" in r.stderr


def test_publish_desktop_ignores_what_the_packager_ignores(tmp_path):
    root = _sandbox(tmp_path)
    for d in ("node_modules/dep", "dist-pack", "vendor-cache", "build"):
        (root / "desktop" / d).mkdir(parents=True)
        (root / "desktop" / d / "x.js").write_text(f"x='{PLANTED_DOMAIN}'\n")
    (root / "desktop" / "server-default.json").write_text(f'{{"serverBase": "https://{PLANTED_DOMAIN}"}}\n')
    r = _run(["bash", str(root / "tools/publish_desktop.sh"), "--gate-only"], _env(tmp_path))
    assert r.returncode == 0, r.stdout + r.stderr


# ---------------------------------------------------------------- mac/setup.sh

def test_mac_setup_refuses_planted_literal_before_installing(tmp_path):
    root = _sandbox(tmp_path)
    (root / "mac" / "imessage_bridge.py").write_text(f'URL = "https://{PLANTED_DOMAIN}"\n')
    r = _run(["bash", str(root / "mac/setup.sh")], _env(tmp_path))
    assert r.returncode == 1, r.stdout + r.stderr
    assert "REFUSED by the leak gate" in r.stdout
    assert "LEAK GATE REFUSED" in r.stderr
    assert not (tmp_path / "Library").exists()  # no LaunchAgent written
    assert not (root / "mac" / ".env").exists()


@pytest.mark.skipif(platform.system() == "Darwin", reason="past the gate it would really install")
def test_mac_setup_clean_tree_passes_the_gate(tmp_path):
    root = _sandbox(tmp_path)
    r = _run(["bash", str(root / "mac/setup.sh")], _env(tmp_path))
    out = r.stdout + r.stderr
    assert "LEAK GATE: clean" in out
    # past the gate, the next step is the macOS check, which fails here
    assert "must run on macOS" in out
    assert r.returncode == 1


def test_mac_setup_ignores_local_env_and_venv(tmp_path):
    root = _sandbox(tmp_path)
    (root / "mac" / ".env").write_text(f"NEO_VPS_URL=https://{PLANTED_DOMAIN}\n")
    (root / "mac" / ".venv" / "lib").mkdir(parents=True)
    (root / "mac" / ".venv" / "lib" / "x.py").write_text(f"x='{PLANTED_DOMAIN}'\n")
    r = _run(["bash", str(root / "mac/setup.sh")], _env(tmp_path))
    assert "LEAK GATE: clean" in r.stdout + r.stderr


# ---------------------------------------------------------------- the shipped trees

def test_real_client_trees_carry_no_generic_leaks():
    """The committed desktop/ and mac/ pass the generic detectors (no roster:
    the suite must not depend on this box's names)."""
    excl = ["dist/**", "dist-pack/**", "vendor-cache/**", "vendor/**", "node_modules/**",
            "build/**", "README*", "server-default.json", "config.json", ".venv/**", ".env"]
    # The committed allowlist applies, exactly as publish_desktop.sh applies it:
    # every entry there carries a justification (load_allowlist enforces it).
    allow = lc.load_allowlist(lc.DEFAULT_ALLOWLIST)
    for d in ("desktop", "mac"):
        hits = lc.scan_tree(REPO_ROOT / d, allowlist=allow, roster=None, exclude=excl)
        assert lc.blocking(hits) == [], [(h.file, h.line, h.pattern) for h in lc.blocking(hits)]
