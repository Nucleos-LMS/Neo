"""The desktop app's folders are named Neo for new installs and never move
for existing ones (open-source prep).

Two folders carried the old name through 0.8.x:
  * ~/.echo-desktop: config.json (paired-device token, server), update state
    and the bridge Chrome profile with the person's signed-in sessions;
  * <appData>/echo-desktop: Electron's userData, named after package.json
    "name" (no top-level productName). The Neo window's cookies and the
    single-instance lock live there.
Renaming either outright would sign every existing install out of the Neo
window and its bridge Chrome on the next update. So: a machine with neither
folder starts in the Neo name, a machine with only the old one keeps it.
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
INSTALL_SH = REPO / "neo" / "web" / "static" / "desktop" / "install.sh"
INSTALL_PS1 = REPO / "neo" / "web" / "static" / "desktop" / "install.ps1"

node = pytest.mark.skipif(shutil.which("node") is None, reason="node not available")


def _config(home: Path, appdata: Path) -> dict:
    js = (
        "const c=require('./config');"
        f"console.log(JSON.stringify({{dir:c.CONFIG_DIR, path:c.CONFIG_PATH,"
        f" profile:c.CHROME_PROFILE_DIR,"
        f" userData:c.resolveUserDataDir({json.dumps(str(appdata))})}}));"
    )
    out = subprocess.run(["node", "-e", js], cwd=DESKTOP, capture_output=True, text=True,
                         env={"HOME": str(home), "USERPROFILE": str(home), "PATH": f"{Path(shutil.which('node')).parent}:/usr/bin:/bin"},
                         timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@node
@pytest.mark.parametrize("present,expected", [
    ([], ".neo-desktop"),                                # a new machine
    ([".echo-desktop"], ".echo-desktop"),                # installed before the rename
    ([".neo-desktop"], ".neo-desktop"),
    ([".neo-desktop", ".echo-desktop"], ".neo-desktop"),
])
def test_config_dir_new_name_unless_only_the_old_one_exists(tmp_path, present, expected):
    home = tmp_path / "home"
    for d in present:
        (home / d).mkdir(parents=True)
    got = _config(home, tmp_path / "appdata")
    assert got["dir"] == str(home / expected)
    # Everything else hangs off the same folder: the token, the Chrome profile.
    assert got["path"] == str(home / expected / "config.json")
    assert got["profile"] == str(home / expected / "chrome-profile")


@node
@pytest.mark.parametrize("present,expected", [
    ([], "neo-desktop"),
    (["echo-desktop"], "echo-desktop"),
    (["neo-desktop"], "neo-desktop"),
    (["neo-desktop", "echo-desktop"], "neo-desktop"),
])
def test_user_data_dir_new_name_unless_only_the_old_one_exists(tmp_path, present, expected):
    appdata = tmp_path / "appdata"
    for d in present:
        (appdata / d).mkdir(parents=True)
    got = _config(tmp_path / "home", appdata)
    assert got["userData"] == str(appdata / expected)


def test_main_pins_user_data_before_anything_reads_it():
    src = (DESKTOP / "main.js").read_text()
    pin = src.find("app.setPath('userData', config.resolveUserDataDir(app.getPath('appData')))")
    assert pin != -1, "main.js must pin userData through config.resolveUserDataDir"
    # The single-instance lock and every window session live under userData.
    for later in ("requestSingleInstanceLock", "new BrowserWindow", "app.whenReady"):
        idx = src.find(later)
        assert idx == -1 or idx > pin, f"{later} runs before userData is pinned"


def test_package_name_is_neo_and_the_lockfile_agrees():
    pkg = json.loads((DESKTOP / "package.json").read_text())
    lock = json.loads((DESKTOP / "package-lock.json").read_text())
    assert pkg["name"] == "neo-desktop"
    assert lock["name"] == pkg["name"] and lock["packages"][""]["name"] == pkg["name"]
    # The visible names were already Neo; keep them (permission grants and
    # the neo:// scheme are keyed on these).
    assert pkg["build"]["productName"] == "Neo"
    assert pkg["build"]["appId"] == "com.neo.desktop"


def _install_sh_conf_dir(home: Path) -> str:
    src = INSTALL_SH.read_text()
    m = re.search(r'^CONF_DIR="\$HOME/\.neo-desktop"\n(?:.*\n)*?^fi\n', src, re.M)
    assert m, "install.sh must choose CONF_DIR with the same rule as config.js"
    out = subprocess.run(["bash", "-c", m.group(0) + 'printf %s "$CONF_DIR"'],
                         env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
                         capture_output=True, text=True, timeout=10)
    assert out.returncode == 0, out.stderr
    return out.stdout


@pytest.mark.parametrize("present,expected", [
    ([], ".neo-desktop"),
    ([".echo-desktop"], ".echo-desktop"),
    ([".neo-desktop", ".echo-desktop"], ".neo-desktop"),
])
def test_install_sh_writes_where_the_app_reads(tmp_path, present, expected):
    for d in present:
        (tmp_path / d).mkdir(parents=True)
    assert _install_sh_conf_dir(tmp_path) == str(tmp_path / expected)


def test_install_ps1_uses_the_same_rule():
    src = INSTALL_PS1.read_text()
    assert "$confDir = Join-Path $env:USERPROFILE '.neo-desktop'" in src
    assert ("if (-not (Test-Path $confDir) -and (Test-Path $legacyConfDir)) "
            "{ $confDir = $legacyConfDir }") in src
    # The fallback is decided before the folder is created.
    assert src.index("$legacyConfDir }") < src.index("New-Item -ItemType Directory -Force -Path $confDir")


@node
@pytest.mark.parametrize("name", [".neo-desktop", ".echo-desktop"])
@pytest.mark.parametrize("sub", ["", "/config.json", "/chrome-profile"])
def test_old_copies_refuses_either_config_dir_by_name(name, sub):
    """Removal refuses this app's own settings for the specific reason, under
    both names (an install from before the rename keeps ~/.echo-desktop)."""
    p = f"/Users/pat/{name}{sub}"
    js = (
        "const oc=require('./old_copies');"
        f"oc.pathAllowed({json.dumps(p)}, {{home:'/Users/pat', realpath: async (x)=>x,"
        " execPath:'/Applications/Neo.app/Contents/MacOS/Neo'})"
        ".then((r)=>console.log(JSON.stringify(r)));"
    )
    out = subprocess.run(["node", "-e", js], cwd=DESKTOP, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == "Neo's own settings are never removed"
