"""A Windows box with no Chrome installs one itself.

The bridge IS a Chrome. On Alex's fresh Windows 11 VM the device paired, the
heartbeat worked, and the bridge then stopped dead on ``Google Chrome not
found. Install Chrome, or set chromePath in …`` — a dependency the person is
expected to go and fetch. These drive the REAL desktop/*.js under node with
``process.platform`` faked to win32 (same harness as
test_desktop_windows_support.py), plus text checks on the two installers.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
BRIDGE_JS = REPO / "desktop" / "bridge.js"
CHROME_SETUP_JS = REPO / "desktop" / "chrome_setup.js"
UPDATER_JS = REPO / "desktop" / "updater.js"
INSTALL_PS1 = REPO / "neo" / "web" / "static" / "desktop" / "install.ps1"
INSTALLER_NSI = REPO / "desktop" / "installer.nsi"
PUBLISH_SH = REPO / "tools" / "publish_desktop.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None or not CHROME_SETUP_JS.exists(),
    reason="node (or desktop/*.js) not available",
)

HARNESS = """
const Module = require('module');
const origLoad = Module._load;
const spawned = [];
const electronStub = {
  app: { getVersion: () => '0.6.0', relaunch: () => {}, exit: () => {} },
  BrowserWindow: { getAllWindows: () => [] }
};
const cpStub = {
  spawn: (cmd, args, opts) => {
    spawned.push({ cmd, args });
    return { on: () => {}, unref: () => {}, stdout: { on: () => {} },
             stderr: { on: () => {} }, kill: () => {} };
  },
  spawnSync: () => ({ status: 0 })
};
Module._load = function (request, parent, isMain) {
  if (request === 'electron') return electronStub;
  if (request === 'child_process' && global.__stubChildProcess) return cpStub;
  return origLoad.apply(this, arguments);
};
Object.defineProperty(process, 'platform', { value: 'win32' });
const out = { log: [], spawned };
const log = (l) => out.log.push(l);
"""


def _run(body: str, tmp_path: Path, stub_child_process: bool = False) -> dict:
    pre = "global.__stubChildProcess = true;\n" if stub_child_process else ""
    script = (
        pre
        + HARNESS
        + "(async () => {\n"
        + textwrap.indent(textwrap.dedent(body), "  ")
        + "\n  console.log(JSON.stringify(out));\n"
        + "})().catch((e) => { console.error(e); process.exit(1); });\n"
    )
    res = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            "BRIDGE_JS": str(BRIDGE_JS),
            "CHROME_SETUP_JS": str(CHROME_SETUP_JS),
            "UPDATER_JS": str(UPDATER_JS),
            "HOME": str(tmp_path),
            "PATH": f"{Path(shutil.which('node')).parent}:/usr/bin:/bin",
        },
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip().splitlines()[-1])


def test_installer_arch_follows_windows_not_the_emulated_process(tmp_path: Path) -> None:
    """Neo ships one win32-x64 build, so an ARM64 machine runs it emulated and
    process.arch lies ('x64' on Alex's ARM VM). PROCESSOR_ARCHITEW6432 is the
    native arch; picking off it keeps ARM64 machines on ARM64 Chrome."""
    out = _run(
        """
        const cs = require(process.env.CHROME_SETUP_JS);
        process.env.PROCESSOR_ARCHITECTURE = 'AMD64';
        delete process.env.PROCESSOR_ARCHITEW6432;
        out.plainX64 = cs.windowsArch();
        process.env.PROCESSOR_ARCHITEW6432 = 'ARM64';
        out.emulatedOnArm = cs.windowsArch();
        out.urls = cs.INSTALLERS;
        """,
        tmp_path,
    )
    assert out["plainX64"] == "x64"
    assert out["emulatedOnArm"] == "arm64"
    assert set(out["urls"]) == {"x64", "arm64"}
    for url in out["urls"].values():
        assert url.startswith("https://dl.google.com/")


def test_existing_chrome_is_used_and_nothing_is_downloaded(tmp_path: Path) -> None:
    out = _run(
        """
        const cs = require(process.env.CHROME_SETUP_JS);
        out.path = await cs.ensureChrome({ detect: () => 'C:/x/chrome.exe', log });
        """,
        tmp_path,
    )
    assert out["path"] == "C:/x/chrome.exe"
    assert out["log"] == []


def test_auto_install_can_be_turned_off(tmp_path: Path) -> None:
    """Installing software on someone's machine is a thing they get to refuse
    (config autoInstallChrome:false) — and refusing it must not hang or throw,
    just report."""
    out = _run(
        """
        const cs = require(process.env.CHROME_SETUP_JS);
        out.path = await cs.ensureChrome({ detect: () => null, log, allow: false });
        """,
        tmp_path,
    )
    assert out["path"] is None
    assert any("autoInstallChrome" in line for line in out["log"])


def test_edge_is_a_fallback_only_when_asked_for(tmp_path: Path) -> None:
    """Edge is Chromium and is on every Windows, so a machine where the Chrome
    install failed still gets a bridge. It must NOT win while a real Chrome
    exists, and must not be picked unless the caller asks."""
    pf = tmp_path / "pf"
    (pf / "Microsoft" / "Edge" / "Application").mkdir(parents=True)
    (pf / "Microsoft" / "Edge" / "Application" / "msedge.exe").write_text("x")
    out = _run(
        f"""
        const {{ detectChromePath }} = require(process.env.BRIDGE_JS);
        process.env.PROGRAMFILES = {json.dumps(str(pf))};
        process.env['PROGRAMFILES(X86)'] = {json.dumps(str(pf))};
        process.env.LOCALAPPDATA = {json.dumps(str(tmp_path / "local"))};
        out.withoutEdge = detectChromePath('');
        out.withEdge = detectChromePath('', {{ allowEdge: true }});
        """,
        tmp_path,
    )
    assert out["withoutEdge"] is None
    assert out["withEdge"].endswith("msedge.exe")

    # A real Chrome always outranks Edge.
    chrome = pf / "Google" / "Chrome" / "Application"
    chrome.mkdir(parents=True)
    (chrome / "chrome.exe").write_text("x")
    out2 = _run(
        f"""
        const {{ detectChromePath }} = require(process.env.BRIDGE_JS);
        process.env.PROGRAMFILES = {json.dumps(str(pf))};
        process.env['PROGRAMFILES(X86)'] = {json.dumps(str(pf))};
        process.env.LOCALAPPDATA = {json.dumps(str(tmp_path / "local"))};
        out.picked = detectChromePath('', {{ allowEdge: true }});
        """,
        tmp_path,
    )
    assert out2["picked"].endswith("chrome.exe")


def test_update_carries_the_uninstaller_into_the_new_install(tmp_path: Path) -> None:
    """The Windows self-update replaces the whole install DIRECTORY. The .exe
    installer writes an uninstaller into it, so without this the first
    auto-update leaves an Add/Remove Programs entry pointing at nothing."""
    root = tmp_path / "Programs" / "Echo"
    root.mkdir(parents=True)
    (root / "Echo.exe").write_text("old")
    (root / "Uninstall Echo.exe").write_text("uninstaller")
    # installUpdate creates this when it downloads the tgz into it.
    (tmp_path / ".echo-desktop" / "updates").mkdir(parents=True)
    staging = tmp_path / "staging"
    (staging / "Echo").mkdir(parents=True)
    (staging / "Echo" / "Echo.exe").write_text("new")
    out = _run(
        f"""
        const updater = require(process.env.UPDATER_JS);
        out.ok = await updater.installWinSwap({json.dumps(str(root))},
          {json.dumps(str(staging))}, {json.dumps(str(tmp_path / "x.tgz"))},
          '9.9.9', log);
        """,
        tmp_path,
        stub_child_process=True,
    )
    assert out["ok"] is True
    carried = staging / "Echo" / "Uninstall Echo.exe"
    assert carried.exists(), "the uninstaller must ride along into the new dir"
    assert carried.read_text() == "uninstaller"


def test_install_ps1_installs_chrome_only_when_it_is_missing() -> None:
    ps1 = INSTALL_PS1.read_text()
    assert "ChromeStandaloneSetup64.exe" in ps1
    assert "ChromeStandaloneSetupArm64.exe" in ps1, "ARM64 Windows needs ARM64 Chrome"
    assert "PROCESSOR_ARCHITEW6432" in ps1
    assert "'/silent', '/install'" in ps1
    # Untagged standalone setup installs only GoogleUpdater.
    assert "dl.google.com/chrome/install/" not in ps1
    assert ps1.count("appguid%3D%7B8A69D345-D564-463C-AFF1-A69D9E530F96%7D") == 2
    assert "needsadmin%3Dfalse" in ps1
    # PS 5.1's progress bar throttles every download: off for the whole script,
    # before the first Invoke-WebRequest.
    assert ps1.index("$ProgressPreference = 'SilentlyContinue'") < ps1.index("Invoke-WebRequest $")
    # Guarded by a detection pass, not unconditional.
    assert "if (Find-Chrome)" in ps1
    # Per-user: nothing here may elevate.
    assert "RunAs" not in ps1 and "msiexec" not in ps1


def test_nsis_installer_is_per_user_and_removable() -> None:
    """The double-click installer must not need an admin password (the
    self-updater replaces its own directory, which it can only do unelevated
    if that directory is the user's) and must leave a working uninstall."""
    nsi = INSTALLER_NSI.read_text()
    assert "RequestExecutionLevel user" in nsi
    # Named Neo from 0.7.0; a legacy Neo install updates in place.
    assert "$LOCALAPPDATA\\Programs\\Neo" in nsi
    assert 'WriteUninstaller "$INSTDIR\\Uninstall Neo.exe"' in nsi
    assert "CurrentVersion\\Uninstall\\Neo" in nsi
    # Per-user means HKCU; an HKLM write would fail without elevation.
    assert "HKLM" not in nsi
    # The person's paired token / Chrome profile is not ours to delete.
    assert ".echo-desktop" in nsi


def test_publish_builds_the_setup_exe_with_plain_makensis() -> None:
    """electron-builder's nsis target needs wine and this box has none; plain
    makensis does not. A missing makensis must only skip the .exe, never fail
    the publish that the Macs' auto-update depends on."""
    sh = PUBLISH_SH.read_text()
    assert "installer.nsi" in sh
    assert "makensis" in sh
    assert "Echo-Setup.exe" in sh, "the stable download link the web app points at"
    assert "WARN: makensis not found" in sh
    # Built from the packager output, NOT an electron-builder asar (the
    # bundled cloudflared.exe has to stay an executable file on disk).
    assert "dist-pack/Neo-win32-x64" in sh


def test_app_chrome_fallback_uses_the_tagged_installer() -> None:
    js = (REPO / "desktop" / "chrome_setup.js").read_text()
    assert "dl.google.com/chrome/install/" not in js
    assert "appguid%3D%7B8A69D345-D564-463C-AFF1-A69D9E530F96%7D" in js
    assert "needsadmin%3Dfalse" in js
