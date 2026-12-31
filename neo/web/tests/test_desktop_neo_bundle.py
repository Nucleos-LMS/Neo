"""The desktop app ships as Neo and never names the wrong instance.

An instance with its own name installed a desktop app whose window, tray,
Info.plist and installer all said "Neo" and whose bridge pointed at a
different server. From 0.7.0 the app is packaged as Neo; these pin the parts
that keep EXISTING Neo installs alive through that rename:

- the self-updater swaps either bundle (Neo.app / Echo.app, Neo\\Neo.exe /
  Neo\\Echo.exe) into the install that is RUNNING, at its existing path;
- the manifest's plain keys stay Echo-shaped (what a 0.6.x updater can
  consume) and the Neo archives sit under a ``neo`` sub-key 0.7.0+ prefers;
- the installers always point the app at the server they were served from;
- the window title and the login page name the instance.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
DESKTOP = REPO / "desktop"
UPDATER_JS = DESKTOP / "updater.js"
BUNDLE_JS = DESKTOP / "bundle.js"
SERVER_JS = DESKTOP / "server.js"
INSTALL_SH = REPO / "neo" / "web" / "static" / "desktop" / "install.sh"
INSTALL_PS1 = REPO / "neo" / "web" / "static" / "desktop" / "install.ps1"
PUBLISH_SH = REPO / "tools" / "publish_desktop.sh"
PACKAGE_JSON = DESKTOP / "package.json"

node = pytest.mark.skipif(shutil.which("node") is None, reason="node not available")

HARNESS = """
const Module = require('module');
const origLoad = Module._load;
const spawned = [];
const synced = [];
const relaunched = [];
const electronStub = {
  app: { getVersion: () => '0.6.0', relaunch: (o) => relaunched.push(o || null),
         exit: () => {} },
  BrowserWindow: { getAllWindows: () => [] }
};
const cpStub = {
  spawn: (cmd, args, opts) => {
    spawned.push({ cmd, args });
    return { on: () => {}, unref: () => {}, stdout: { on: () => {} },
             stderr: { on: () => {} }, kill: () => {} };
  },
  // mv is real (the swap must actually happen); codesign is stubbed.
  spawnSync: (cmd, args, opts) => {
    synced.push({ cmd, args });
    if (cmd === 'codesign' && global.__codesignOut) {
      const r = global.__codesignOut(args);
      if (r) return r;
    }
    if (cmd === 'codesign' && global.__codesignFail && global.__codesignFail(args)) return { status: 1 };
    if (cmd === 'mv') {
      try { require('fs').renameSync(args[0], args[1]); return { status: 0 }; }
      catch (e) { return { status: 1 }; }
    }
    return { status: 0 };
  }
};
Module._load = function (request, parent, isMain) {
  if (request === 'electron') return electronStub;
  if (request === 'child_process' && global.__stubChildProcess) return cpStub;
  return origLoad.apply(this, arguments);
};
if (global.__platform) Object.defineProperty(process, 'platform', { value: global.__platform });
const out = { log: [], spawned, synced, relaunched };
const log = (l) => out.log.push(l);
"""


def _run(body: str, tmp_path: Path, platform: str | None = None) -> dict:
    pre = "global.__stubChildProcess = true;\n"
    if platform:
        pre += f"global.__platform = {json.dumps(platform)};\n"
    script = (
        pre + HARNESS + "(async () => {\n"
        + textwrap.indent(textwrap.dedent(body), "  ")
        + "\n  console.log(JSON.stringify(out));\n"
        + "})().catch((e) => { console.error(e); process.exit(1); });\n"
    )
    res = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, timeout=60,
        env={"UPDATER_JS": str(UPDATER_JS), "BUNDLE_JS": str(BUNDLE_JS),
             "SERVER_JS": str(SERVER_JS), "HOME": str(tmp_path),
             "PATH": f"{Path(shutil.which('node')).parent}:/usr/bin:/bin"},
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip().splitlines()[-1])


def _mac_app(parent: Path, name: str, exe: str | None = None, marker: str = "") -> Path:
    app = parent / f"{name}.app"
    macos = app / "Contents" / "MacOS"
    macos.mkdir(parents=True)
    (macos / (exe or name)).write_text(marker or name)
    return app


def _apps_after_cleanup(apps: Path, out: dict) -> list[str]:
    """What /Applications holds once the swap's detached ``rm -rf`` has run
    (the harness stubs spawn, so apply the rm it asked for here)."""
    for call in out["spawned"]:
        if call["cmd"] == "rm":
            for t in call["args"][1:]:
                shutil.rmtree(t, ignore_errors=True)
    return sorted(p.name for p in apps.iterdir())


# --- the pure bundle logic --------------------------------------------------

@node
def test_staged_mac_bundle_finds_neo_or_echo(tmp_path: Path) -> None:
    neo = tmp_path / "a"
    _mac_app(neo, "Neo")
    echo = tmp_path / "b"
    _mac_app(echo, "Echo")
    odd = tmp_path / "c"
    _mac_app(odd, "Neo", exe="Neo Helper Main")
    empty = tmp_path / "d"
    empty.mkdir()
    out = _run(
        f"""
        const b = require(process.env.BUNDLE_JS);
        out.neo = b.stagedMacBundle({json.dumps(str(neo))});
        out.echo = b.stagedMacBundle({json.dumps(str(echo))});
        out.odd = b.stagedMacBundle({json.dumps(str(odd))});
        out.none = b.stagedMacBundle({json.dumps(str(empty))});
        out.exec = b.macExecPath('/Applications/Echo.app', 'Neo');
        """,
        tmp_path,
    )
    assert out["neo"] == {"app": str(neo / "Neo.app"), "exeName": "Neo"}
    assert out["echo"] == {"app": str(echo / "Echo.app"), "exeName": "Echo"}
    assert out["odd"]["exeName"] == "Neo Helper Main"
    assert out["none"] is None
    assert out["exec"] == "/Applications/Echo.app/Contents/MacOS/Neo"


@node
def test_installed_win_exe_accepts_both_names(tmp_path: Path) -> None:
    out = _run(
        """
        const b = require(process.env.BUNDLE_JS);
        out.r = ['C:/x/Neo.exe', 'C:/x/Echo.exe', 'C:/x/ECHO.EXE', 'C:/x/electron.exe']
          .map(b.isInstalledWinExe);
        """,
        tmp_path,
    )
    assert out["r"] == [True, True, True, False]


# --- the mac swap: an Echo.app install takes a Neo.app archive ---------------

@node
def test_mac_swap_of_a_neo_archive_replaces_echo_app_with_neo_app(tmp_path: Path) -> None:
    """0.6.6 -> 0.8.x: the Mac ends up with Neo.app and NO Echo.app beside it."""
    apps = tmp_path / "Applications"
    root = _mac_app(apps, "Echo", marker="old")
    staging = tmp_path / "staging"
    _mac_app(staging, "Neo", marker="new")
    out = _run(
        f"""
        const updater = require(process.env.UPDATER_JS);
        out.ok = await updater.installMacSwap({json.dumps(str(root))},
          {json.dumps(str(staging))}, {json.dumps(str(tmp_path / "x.tgz"))},
          '0.8.1', log);
        """,
        tmp_path,
        platform="darwin",
    )
    assert out["ok"] is True
    assert (apps / "Neo.app" / "Contents" / "MacOS" / "Neo").read_text() == "new"
    # Never two apps side by side: Echo.app and its .old-<ts> are gone.
    assert _apps_after_cleanup(apps, out) == ["Neo.app"]
    # The relaunch names Neo.app, so the Dock / menu bar say Neo.
    assert out["relaunched"] == [
        {"execPath": str(apps / "Neo.app" / "Contents" / "MacOS" / "Neo")}
    ]
    stamp = json.loads((tmp_path / ".neo-desktop" / "update-state.json").read_text())
    assert stamp["version"] == "0.8.1"
    assert stamp["bundle"] == "Neo" and stamp["renamedFrom"] == "Echo"


@node
def test_mac_rename_swap_replaces_a_stray_neo_app_too(tmp_path: Path) -> None:
    """A leftover Neo.app next to the running Echo.app is replaced, not doubled."""
    apps = tmp_path / "Applications"
    root = _mac_app(apps, "Echo", marker="old")
    _mac_app(apps, "Neo", marker="stray")
    staging = tmp_path / "staging"
    _mac_app(staging, "Neo", marker="new")
    out = _run(
        f"""
        const updater = require(process.env.UPDATER_JS);
        out.ok = await updater.installMacSwap({json.dumps(str(root))},
          {json.dumps(str(staging))}, {json.dumps(str(tmp_path / "x.tgz"))},
          '0.8.1', log);
        """,
        tmp_path,
        platform="darwin",
    )
    assert out["ok"] is True
    assert _apps_after_cleanup(apps, out) == ["Neo.app"]
    assert (apps / "Neo.app" / "Contents" / "MacOS" / "Neo").read_text() == "new"


@node
def test_mac_neo_install_updates_in_place(tmp_path: Path) -> None:
    apps = tmp_path / "Applications"
    root = _mac_app(apps, "Neo", marker="old")
    staging = tmp_path / "staging"
    _mac_app(staging, "Neo", marker="new")
    out = _run(
        f"""
        const updater = require(process.env.UPDATER_JS);
        out.ok = await updater.installMacSwap({json.dumps(str(root))},
          {json.dumps(str(staging))}, {json.dumps(str(tmp_path / "x.tgz"))},
          '0.8.1', log);
        """,
        tmp_path,
        platform="darwin",
    )
    assert out["ok"] is True
    assert _apps_after_cleanup(apps, out) == ["Neo.app"]
    assert (root / "Contents" / "MacOS" / "Neo").read_text() == "new"


def _swap_on_macos(tmp_path: Path, has: str, plist: str | None) -> tuple[Path, dict]:
    apps = tmp_path / "Applications"
    root = _mac_app(apps, "Neo", marker="old")
    staging = tmp_path / "staging"
    app = _mac_app(staging, "Neo", marker="new")
    if plist is not None:
        (app / "Contents" / "Info.plist").write_text(plist)
    out = _run(
        f"""
        process.getSystemVersion = () => {json.dumps(has)};
        const updater = require(process.env.UPDATER_JS);
        try {{
          out.ok = await updater.installMacSwap({json.dumps(str(root))},
            {json.dumps(str(staging))}, {json.dumps(str(tmp_path / "x.tgz"))},
            '3.8.0', log);
        }} catch (e) {{ out.error = e.message; }}
        """,
        tmp_path,
        platform="darwin",
    )
    return root, out


_NEEDS_13 = "<dict><key>LSMinimumSystemVersion</key>\n\t<string>13.0</string></dict>"


@node
@pytest.mark.parametrize("has", ["10.15.7", "11.7.10", "12.7.6"])
def test_mac_too_old_for_the_update_keeps_the_app_it_has(tmp_path: Path, has: str) -> None:
    """Electron 44 dropped macOS 12: such an app would never open, and the
    swap deletes the one that works."""
    root, out = _swap_on_macos(tmp_path, has, _NEEDS_13)
    assert "needs macOS 13.0 or newer" in out["error"] and has in out["error"]
    assert (root / "Contents" / "MacOS" / "Neo").read_text() == "old"
    assert out["relaunched"] == []
    assert not [c for c in out["synced"] if c["cmd"] in ("mv", "codesign")]
    # Only the download is thrown away.
    assert [c["args"] for c in out["spawned"] if c["cmd"] == "rm"] == [
        ["-rf", str(tmp_path / "x.tgz"), str(tmp_path / "staging")]
    ]


@node
@pytest.mark.parametrize(
    ("has", "plist"),
    [("13.0", _NEEDS_13), ("13.7.1", _NEEDS_13), ("26.2", _NEEDS_13),
     ("12.7.6", "<dict></dict>"), ("12.7.6", None)],
)
def test_mac_new_enough_takes_the_update(tmp_path: Path, has: str, plist: str | None) -> None:
    root, out = _swap_on_macos(tmp_path, has, plist)
    assert out.get("ok") is True, out
    assert (root / "Contents" / "MacOS" / "Neo").read_text() == "new"


@pytest.mark.parametrize(
    ("has", "needs", "stops"),
    [("12.7.6", "13.0", True), ("10.15.7", "13.0", True), ("13.0", "13.0", False),
     ("26.2", "13.0", False), ("12.7.6", "", False), ("", "13.0", False)],
)
def test_install_sh_refuses_a_mac_too_old_before_it_deletes(
    tmp_path: Path, has: str, needs: str, stops: bool
) -> None:
    text = INSTALL_SH.read_text()
    a, b = text.index('NEEDS="$(plutil'), text.index('mv "$NEW" "$DEST"')
    assert 'rm -rf "$DEST"' in text[a:b]
    fake = tmp_path / "bin"
    fake.mkdir()
    for name, said in (("sw_vers", has), ("plutil", needs), ("osascript", "")):
        (fake / name).write_text(f"#!/bin/bash\necho '{said}'\n")
        (fake / name).chmod(0o755)
    dest = _mac_app(tmp_path / "Applications", "Neo", marker="old")
    r = subprocess.run(
        ["bash", "-euc", f'NEW={tmp_path}/x/Neo.app; DEST={dest}\n' + text[a:b]],
        env={"PATH": f"{fake}:/usr/bin:/bin"}, capture_output=True, text=True, timeout=30)
    assert dest.exists() is stops, r.stderr
    assert r.returncode == (1 if stops else 0), r.stderr
    if stops:
        assert "Neo needs macOS 13.0 or newer" in r.stderr


_MANIFEST_081 = {
    "version": "0.8.1",
    "mac": {
        "version": "0.8.1",
        "arm64": "Echo-0.8.1-mac-AppleSilicon.tgz",
        "x64": "Echo-0.8.1-mac-Intel.tgz",
        "neo": {"arm64": "Neo-0.8.1-arm64.tgz", "x64": "Neo-0.8.1-x64.tgz"},
    },
    "win": {"version": "0.8.1", "x64": "Echo-0.8.1-windows-x64.tgz",
            "neo": {"x64": "Neo-0.8.1-win-x64.tgz"}},
}


@node
def test_the_0_6_6_to_0_8_1_hop_ends_on_neo_app(tmp_path: Path) -> None:
    """Hop 1 (the 0.6.6 updater) can only take the Echo archive; hop 2 (the
    new code, still at Echo.app, same version) takes the Neo.app archive."""
    out = _run(
        f"""
        const updater = require(process.env.UPDATER_JS);
        const m = {json.dumps(_MANIFEST_081)};
        // what the NEW code resolves right after hop 1 (running 0.8.1 at Echo.app)
        out.hop2 = updater.resolveUpdate(m, '0.8.1', 'darwin', 'arm64', 'Echo');
        // once it IS Neo.app there is nothing left to do (no loop)
        out.done = updater.resolveUpdate(m, '0.8.1', 'darwin', 'arm64', 'Neo');
        // a newer version is a normal update, Neo archive preferred
        out.newer = updater.resolveUpdate(m, '0.8.0', 'darwin', 'x64', 'Echo');
        // never a migrate on Windows, never a downgrade
        out.win = updater.resolveUpdate(m, '0.8.1', 'win32', 'x64', null);
        out.older = updater.resolveUpdate(m, '0.9.0', 'darwin', 'arm64', 'Echo');
        """,
        tmp_path,
    )
    assert out["hop2"] == {"version": "0.8.1", "url": "Neo-0.8.1-arm64.tgz", "migrate": True}
    assert out["done"] == {"version": None}
    assert out["newer"]["url"] == "Neo-0.8.1-x64.tgz" and "migrate" not in out["newer"]
    assert out["win"] == {"version": None}
    assert out["older"] == {"version": None}


@node
def test_rename_note_is_taken_once_and_only_from_neo_app(tmp_path: Path) -> None:
    apps = tmp_path / "Applications"
    root = _mac_app(apps, "Echo", marker="old")
    staging = tmp_path / "staging"
    _mac_app(staging, "Neo", marker="new")
    neo_exe = apps / "Neo.app" / "Contents" / "MacOS" / "Neo"
    echo_exe = apps / "Echo.app" / "Contents" / "MacOS" / "Echo"
    out = _run(
        f"""
        const updater = require(process.env.UPDATER_JS);
        // the stub app reports 0.6.0; swap "to" that version
        out.ok = await updater.installMacSwap({json.dumps(str(root))},
          {json.dumps(str(staging))}, {json.dumps(str(tmp_path / "x.tgz"))},
          '0.6.0', log);
        Object.defineProperty(process, 'execPath', {{ value: {json.dumps(str(echo_exe))}, configurable: true }});
        out.fromEcho = updater.takeRenameNote();
        out.stuckAtEcho = updater.lastSwapDidNotTake();
        Object.defineProperty(process, 'execPath', {{ value: {json.dumps(str(neo_exe))}, configurable: true }});
        out.stuckAtNeo = updater.lastSwapDidNotTake();
        out.first = updater.takeRenameNote();
        out.second = updater.takeRenameNote();
        """,
        tmp_path,
        platform="darwin",
    )
    assert out["ok"] is True
    # relaunched the old Echo.app: no note, and the swap is flagged as not taken
    assert out["fromEcho"] is None and out["stuckAtEcho"] is True
    assert out["stuckAtNeo"] is False
    assert out["first"] == "Echo" and out["second"] is None


@node
def test_the_rename_hop_is_not_held_right_after_relaunch(tmp_path: Path) -> None:
    out = _run(
        """
        const updater = require(process.env.UPDATER_JS);
        out.installed = 0; out.held = 0;
        const mk = (up) => updater.makeTick(log, () => {}, {
          check: async () => '0.8.1',
          hold: async () => { out.held += 1; return 'a window is open'; },
          install: async () => { out.installed += 1; },
          loadConfig: () => ({}),
          swapDidNotTake: () => false,
          isMigration: () => true,
          uptime: () => up
        });
        await mk(20)();      // just relaunched after hop 1: install now
        await mk(4000)();    // later in a session: waits like any update
        """,
        tmp_path,
        platform="darwin",
    )
    assert out["installed"] == 1
    assert out["held"] == 1


@node
def test_mac_swap_of_an_echo_archive_still_works(tmp_path: Path) -> None:
    root = _mac_app(tmp_path / "Applications", "Echo", marker="old")
    staging = tmp_path / "staging"
    _mac_app(staging, "Echo", marker="new")
    out = _run(
        f"""
        const updater = require(process.env.UPDATER_JS);
        out.ok = await updater.installMacSwap({json.dumps(str(root))},
          {json.dumps(str(staging))}, {json.dumps(str(tmp_path / "x.tgz"))},
          '0.7.0', log);
        """,
        tmp_path,
        platform="darwin",
    )
    assert out["ok"] is True
    assert (root / "Contents" / "MacOS" / "Echo").read_text() == "new"
    assert out["relaunched"] == [{"execPath": str(root / "Contents" / "MacOS" / "Echo")}]


# --- the windows swap: a Neo archive into a Neo install keeps Echo.exe -----

def _win_swap(tmp_path: Path, installed: str, staged: str) -> tuple[dict, Path, Path]:
    root = tmp_path / "Programs" / installed
    root.mkdir(parents=True)
    (root / f"{installed}.exe").write_text("old")
    (root / f"Uninstall {installed}.exe").write_text("uninstaller")
    (tmp_path / ".echo-desktop" / "updates").mkdir(parents=True)
    staging = tmp_path / "staging"
    (staging / staged).mkdir(parents=True)
    (staging / staged / f"{staged}.exe").write_text("new")
    out = _run(
        f"""
        const updater = require(process.env.UPDATER_JS);
        out.ok = await updater.installWinSwap({json.dumps(str(root))},
          {json.dumps(str(staging))}, {json.dumps(str(tmp_path / "x.tgz"))},
          '0.7.0', log);
        """,
        tmp_path,
        platform="win32",
    )
    return out, root, staging / staged


def _swap_script(tmp_path: Path) -> str:
    cmds = list((tmp_path / ".echo-desktop" / "updates").glob("*.cmd"))
    assert cmds, "the swap script was not written"
    return cmds[0].read_text()


@node
def test_win_swap_neo_archive_into_echo_install_keeps_echo_exe(tmp_path: Path) -> None:
    out, root, new_dir = _win_swap(tmp_path, "Echo", "Neo")
    assert out["ok"] is True
    # Renamed so the Start-menu shortcut and uninstall entry stay valid.
    assert (new_dir / "Echo.exe").read_text() == "new"
    assert not (new_dir / "Neo.exe").exists()
    assert (new_dir / "Uninstall Echo.exe").read_text() == "uninstaller"
    script = _swap_script(tmp_path)
    # path.join on this (posix) host; on Windows the separator is "\\".
    assert f'start "" "{root / "Echo.exe"}"' in script
    assert "Neo.exe" not in script


@node
def test_win_swap_fresh_neo_install(tmp_path: Path) -> None:
    out, root, new_dir = _win_swap(tmp_path, "Neo", "Neo")
    assert out["ok"] is True
    assert (new_dir / "Neo.exe").read_text() == "new"
    assert (new_dir / "Uninstall Neo.exe").read_text() == "uninstaller"
    assert "Neo.exe" in _swap_script(tmp_path)


# --- the manifest: legacy keys Echo-shaped, `neo` preferred by 0.7.0+ --------

@node
def test_asset_url_prefers_the_neo_subkey(tmp_path: Path) -> None:
    manifest = {
        "version": "0.7.0",
        "mac": {"arm64": "/a/Echo-arm.tgz", "neo": {"arm64": "/a/Neo-arm.tgz"}},
        "win": {"x64": "/a/Echo-win.tgz"},
    }
    out = _run(
        f"""
        const updater = require(process.env.UPDATER_JS);
        const m = {json.dumps(manifest)};
        out.mac = updater.assetUrlFor ? updater.assetUrlFor(m, 'darwin', 'arm64') : null;
        out.win = updater.assetUrlFor ? updater.assetUrlFor(m, 'win32', 'x64') : null;
        out.has = typeof updater.assetUrlFor;
        """,
        tmp_path,
    )
    assert out["has"] == "function", "assetUrlFor must be exported for this test"
    assert out["mac"] == "/a/Neo-arm.tgz"
    assert out["win"] == "/a/Echo-win.tgz"       # no neo key: legacy still works


def test_publish_manifest_keeps_echo_for_old_updaters() -> None:
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "_dm", REPO / "neo" / "release" / "desktop_manifest.py")
    dm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dm)
    sh = PUBLISH_SH.read_text()
    # publish_desktop.sh writes the manifest through the module, legacy from env.
    assert "neo.release.desktop_manifest" in sh and 'write --version "$VER"' in sh
    # A 0.6.x updater reads the plain keys and only knows Echo.app/Echo.exe:
    # with the default (legacy ON) they stay Echo-shaped.
    assert dm.legacy_from_env({}) is True
    m = dm.build("0.9.0", legacy=True)
    assert m["mac"]["arm64"] == "/static/desktop/Echo-0.9.0-arm64.tgz"
    assert m["win"]["x64"] == "/static/desktop/Echo-0.9.0-win-x64.tgz"
    assert m["mac"]["neo"]["arm64"] == "/static/desktop/Neo-0.9.0-arm64.tgz"
    assert m["win"]["neo"]["x64"] == "/static/desktop/Neo-0.9.0-win-x64.tgz"
    # The compat mac build keeps the OLD bundle id so its TCC grants survive.
    assert "com.neo.desktop" in sh


def test_package_is_named_neo() -> None:
    pkg = json.loads(PACKAGE_JSON.read_text())
    assert pkg["build"]["productName"] == "Neo"
    assert pkg["build"]["appId"] == "com.neo.desktop"
    blob = json.dumps(pkg["build"])
    assert "Echo" not in blob, "no user-visible Echo strings in the packaged app"


@node
def test_window_title_names_the_instance(tmp_path: Path) -> None:
    out = _run(
        """
        const s = require(process.env.SERVER_JS);
        out.a = s.windowTitle('https://neo.acme.example');
        out.b = s.windowTitle('');
        """,
        tmp_path,
    )
    assert out["a"] == "Neo \u2014 neo.acme.example"
    assert out["b"] == "Neo"


# --- the installers point the app at THIS server ----------------------------

def test_install_sh_always_points_at_the_serving_server() -> None:
    sh = INSTALL_SH.read_text()
    assert "Neo-mac-" in sh
    assert "/Applications/Echo.app" in sh, "a legacy install is updated in place"
    assert "plutil -replace serverBase" in sh
    assert "plutil -remove secret" in sh, "the old server's bridge token must not carry over"


def test_install_ps1_always_points_at_the_serving_server() -> None:
    ps1 = INSTALL_PS1.read_text()
    assert "Neo-windows-x64.tgz" in ps1
    assert "Programs\\Echo" in ps1 and "Programs\\Neo" in ps1
    assert "serverBase" in ps1
    assert "secret" in ps1



# --- no user-visible "Echo" left in the desktop app -------------------------

# Every string literal / HTML text in desktop/ that still says "Echo", and why
# it may. Each names the LEGACY app (to find, migrate or remove it) or is an
# internal id the user never sees. A new entry here is a decision, not a fix.
_ECHO_ALLOWED = {
    ("bundle.js", "Echo"),                       # BUNDLE_NAMES: recognise old archives
    ("bundle.js", "Echo.app"),                   # macTargetPath: detect an old install
    ("installer.nsi", "taskkill /IM Echo.exe /F"),  # stop an old copy before install
    ("main.js", "There are no older Neo or Echo apps on this Mac."),  # names the legacy app
    ("main.js", "✗ Older Neo or Echo apps on this Mac — remove…"),  # setup checklist
    ("setup_check.js", "Echo"),                  # app_name: report running as Echo.app
    ("old_copies.js", "Login helper for the old Echo app"),            # names the legacy app
    ("old_copies.html", "older Neo or Echo apps"),                    # names the legacy app
    ("updater.js", "Echo"),                      # renameUpdate: running as Echo.app?
    ("updater.js", "Echo.app"),                  # cleanup regex for Echo.app.old-<ts>
    ("updater.js", "Update available: ${found.version} as Neo.app (replaces Echo.app)"),
    ("updater.js", "downloaded archive has no Neo.app or Echo.app"),
    ("updater.js", "downloaded archive has no Neo.exe or Echo.exe"),
    ("updater.js", "Echo.exe"),                  # Windows keeps the installed exe name
}


def _echo_strings() -> set[tuple[str, str]]:
    import re

    # \bEcho with no trailing \b: a name glued onto the word ("EchoChromeSetup-
    # x64.exe", a temp file a person sees in %TEMP% and in the UAC prompt) is
    # the same leftover as a bare "Echo".
    lit = re.compile(r"""(['"`])((?:(?!\1).)*?\bEcho(?:(?!\1).)*?)\1""")
    found: set[tuple[str, str]] = set()
    for f in sorted(DESKTOP.iterdir()):
        if f.suffix not in {".js", ".html", ".json", ".plist", ".nsi"}:
            continue
        if f.name == "package-lock.json":
            continue
        text = f.read_text()
        if f.suffix == ".html":
            body = re.sub(r"<!--.*?-->|<script.*?</script>|<style.*?</style>", "", text, flags=re.S)
            for m in re.finditer(r">([^<]*\bEcho[^<]*)<", body):
                hit = " ".join(m.group(1).split())
                key = next((a for (n, a) in _ECHO_ALLOWED if n == f.name and a in hit), hit)
                found.add((f.name, key))
        for line in text.splitlines():
            if line.strip().startswith(("//", "*", "/*", ";", "#", "<!--")):
                continue
            for m in lit.finditer(line):
                found.add((f.name, m.group(2)))
    return found


def test_no_user_visible_echo_string_in_the_desktop_app() -> None:
    extra = _echo_strings() - _ECHO_ALLOWED
    assert not extra, f"user-visible 'Echo' left in desktop/: {sorted(extra)}"


def test_package_is_at_least_0_9_4_and_named_neo_everywhere() -> None:
    pkg = json.loads(PACKAGE_JSON.read_text())
    # 0.9.5 ships keep-awake; the floor is what this test pins.
    assert tuple(int(x) for x in pkg["version"].split(".")) >= (0, 9, 4)
    text = json.dumps(pkg)
    assert '"Echo"' not in text and "Echo.app" not in text


# --- MacOS grants must survive an update ------------------------
#
# A bare `codesign --sign -` gives the app no designated requirement, so macOS
# keys every privacy grant to the cdhash of that one build: each update voided
# Accessibility / Screen Recording / Full Disk Access while System Settings
# kept showing them ON, and the setup card asked Avery for all of them again.

_PLIST = ('<?xml version="1.0"?><plist version="1.0"><dict>'
          '<key>CFBundleExecutable</key><string>Neo</string>'
          '<key>CFBundleIdentifier</key>\n  <string>com.neo.desktop</string>'
          '</dict></plist>')


@node
def test_mac_sign_steps_add_a_stable_designated_requirement() -> None:
    p = subprocess.run(["node", "-e", """
const b = require(process.argv[1]);
console.log(JSON.stringify({
  id: b.plistBundleId(process.argv[2]), none: b.plistBundleId('<plist/>'),
  bad: b.plistBundleId('<key>CFBundleIdentifier</key><string>a" or x</string>'),
  steps: b.macSignSteps('/A/Neo.app', 'com.neo.desktop'),
  bare: b.macSignSteps('/A/Neo.app', null)
}));""", str(BUNDLE_JS), _PLIST], capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout)
    assert out["id"] == "com.neo.desktop" and out["none"] is None and out["bad"] is None
    deep, outer = out["steps"]
    assert deep == ["--force", "--deep", "--sign", "-", "/A/Neo.app"]
    # Outer bundle only: --deep would stamp the helpers with the app's id.
    assert "--deep" not in outer
    assert outer[outer.index("-r") + 1] == '=designated => identifier "com.neo.desktop"'
    assert outer[-1] == "/A/Neo.app"
    assert out["bare"] == [deep]


@node
def test_self_update_signs_with_the_stable_requirement(tmp_path: Path) -> None:
    apps = tmp_path / "Applications"
    root = _mac_app(apps, "Neo", marker="old")
    staging = tmp_path / "staging"
    new = _mac_app(staging, "Neo", marker="new")
    (new / "Contents" / "Info.plist").write_text(_PLIST)
    out = _run(
        f"""
        const updater = require(process.env.UPDATER_JS);
        out.ok = await updater.installMacSwap({json.dumps(str(root))},
          {json.dumps(str(staging))}, {json.dumps(str(tmp_path / "x.tgz"))},
          '0.8.6', log);
        """,
        tmp_path,
        platform="darwin",
    )
    assert out["ok"] is True
    signs = [c["args"] for c in out["synced"] if c["cmd"] == "codesign" and "--sign" in c["args"]]
    assert len(signs) == 2, signs
    assert "--deep" in signs[0]
    assert '=designated => identifier "com.neo.desktop"' in signs[1]


@node
def test_a_failed_requirement_step_does_not_cost_the_update(tmp_path: Path) -> None:
    apps = tmp_path / "Applications"
    root = _mac_app(apps, "Neo", marker="old")
    staging = tmp_path / "staging"
    new = _mac_app(staging, "Neo", marker="new")
    (new / "Contents" / "Info.plist").write_text(_PLIST)
    out = _run(
        f"""
        global.__codesignFail = (args) => args.includes('-r');
        const updater = require(process.env.UPDATER_JS);
        out.ok = await updater.installMacSwap({json.dumps(str(root))},
          {json.dumps(str(staging))}, {json.dumps(str(tmp_path / "x.tgz"))},
          '0.8.6', log);
        """,
        tmp_path,
        platform="darwin",
    )
    assert out["ok"] is True
    assert any("stable requirement failed" in l for l in out["log"]), out["log"]


def test_install_sh_signs_with_the_stable_requirement() -> None:
    sh = INSTALL_SH.read_text()
    deep = sh.index("codesign --force --deep --sign -")
    outer = sh.index('codesign --force --sign - -r="designated => identifier \\"$BUNDLE_ID\\""')
    assert deep < outer
    assert "CFBundleIdentifier" in sh


# --- The web app can tell WHICH paired Mac it is running on -----

def test_main_window_exposes_this_device_and_nothing_else() -> None:
    desk = PACKAGE_JSON.parent
    pkg = json.loads(PACKAGE_JSON.read_text())
    assert "app_preload.js" in pkg["build"]["files"]
    pre = (desk / "app_preload.js").read_text()
    # One read-only call; no config, no secret, no bridge controls.
    assert "exposeInMainWorld('echo'" in pre
    assert re.findall(r"ipcRenderer\.invoke\('([^']+)'", pre) == ["device:this"]
    main = (desk / "main.js").read_text()
    assert "preload: path.join(__dirname, 'app_preload.js')" in main
    h = main[main.index("ipcMain.handle('device:this'"):]
    h = h[:h.index("});") ]
    # Answers only this app's own server (or its Settings window).
    assert "serverOrigin()" in h and "return null" in h
    assert "secret" not in h
    assert "this.deviceId = String(data.device_id)" in (desk / "bridge.js").read_text()


# --- A Developer ID signature is never destroyed by the updater ---

_DV_DEVID = """Executable=/A/Neo.app/Contents/MacOS/Neo
Identifier=com.example.neo.desktop
Format=app bundle with Mach-O thin (arm64)
CodeDirectory v=20500 size=1234 flags=0x10000(runtime) hashes=28+7 location=embedded
Signature size=9000
Authority=Developer ID Application: Example Org LLC (ABCDE12345)
Authority=Developer ID Certification Authority
Authority=Apple Root CA
Timestamp=Dec 16, 2026 at 10:00:00 AM
TeamIdentifier=ABCDE12345
"""
_DV_ADHOC = """Executable=/A/Neo.app/Contents/MacOS/Neo
Identifier=com.neo.desktop
CodeDirectory v=20400 size=1234 flags=0x2(adhoc) hashes=28+7 location=embedded
Signature=adhoc
TeamIdentifier=not set
"""
_DV_APPLE_DEV = _DV_DEVID.replace("Developer ID Application: Example Org LLC", "Apple Development: Created via API")


def _sign_decisions(cases: list) -> list:
    p = subprocess.run(["node", "-e", """
const b = require(process.argv[1]);
const cases = JSON.parse(process.argv[2]);
console.log(JSON.stringify(cases.map(([dv, st]) => ({
  keep: b.hasDeveloperIdSignature(dv, st),
  plan: b.macSignPlan('/A/Neo.app', 'com.neo.desktop', dv, st).length,
}))));""", str(BUNDLE_JS), json.dumps(cases)], capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


@node
def test_developer_id_signature_is_kept_everything_else_is_resigned() -> None:
    out = _sign_decisions([
        [_DV_DEVID, 0],                                   # real Developer ID, verifies
        [_DV_DEVID, 1],                                   # Developer ID but seal broken
        [_DV_DEVID, None],                                # verify never ran
        [_DV_ADHOC, 0],                                   # today's ad-hoc build
        ["code object is not signed at all", 1],          # unsigned (Linux-packaged)
        [_DV_APPLE_DEV, 0],                               # dev cert: not a release signature
        [_DV_DEVID.replace("TeamIdentifier=ABCDE12345", "TeamIdentifier=not set"), 0],
        [_DV_DEVID + "Signature=adhoc\n", 0],
        ["", 0],
    ])
    assert out[0] == {"keep": True, "plan": 0}
    for i, o in enumerate(out[1:], 1):
        assert o["keep"] is False and o["plan"] == 2, (i, o)


@node
def test_self_update_keeps_a_developer_id_bundle_untouched(tmp_path: Path) -> None:
    apps = tmp_path / "Applications"
    root = _mac_app(apps, "Neo", marker="old")
    staging = tmp_path / "staging"
    new = _mac_app(staging, "Neo", marker="new")
    (new / "Contents" / "Info.plist").write_text(_PLIST)
    out = _run(
        f"""
        global.__codesignOut = (args) => args[0] === '-dv'
          ? {{ status: 0, stderr: {json.dumps(_DV_DEVID)}, stdout: '' }} : null;
        const updater = require(process.env.UPDATER_JS);
        out.ok = await updater.installMacSwap({json.dumps(str(root))},
          {json.dumps(str(staging))}, {json.dumps(str(tmp_path / "x.tgz"))},
          '0.9.5', log);
        """,
        tmp_path,
        platform="darwin",
    )
    assert out["ok"] is True
    calls = [c["args"] for c in out["synced"] if c["cmd"] == "codesign"]
    assert not [a for a in calls if "--sign" in a], calls
    assert ["--verify", "--deep", "--strict"] == calls[1][:3], calls
    assert any("keeping it" in l for l in out["log"]), out["log"]
    assert (root / "Contents" / "MacOS" / "Neo").read_text() == "new"


@node
def test_self_update_still_adhoc_signs_a_broken_developer_id_seal(tmp_path: Path) -> None:
    apps = tmp_path / "Applications"
    root = _mac_app(apps, "Neo", marker="old")
    staging = tmp_path / "staging"
    new = _mac_app(staging, "Neo", marker="new")
    (new / "Contents" / "Info.plist").write_text(_PLIST)
    out = _run(
        f"""
        global.__codesignOut = (args) => args[0] === '-dv'
          ? {{ status: 0, stderr: {json.dumps(_DV_DEVID)}, stdout: '' }}
          : (args[0] === '--verify' ? {{ status: 1 }} : null);
        const updater = require(process.env.UPDATER_JS);
        out.ok = await updater.installMacSwap({json.dumps(str(root))},
          {json.dumps(str(staging))}, {json.dumps(str(tmp_path / "x.tgz"))},
          '0.9.5', log);
        """,
        tmp_path,
        platform="darwin",
    )
    assert out["ok"] is True
    signs = [c["args"] for c in out["synced"] if c["cmd"] == "codesign" and "--sign" in c["args"]]
    assert len(signs) == 2, signs


# --- the FIRST install keeps a Developer ID signature too ------

def _install_sign_block() -> str:
    sh = INSTALL_SH.read_text()
    return sh[sh.index("# --- neo-sign:begin"):sh.index("# --- neo-sign:end")]


def _run_install_sign(tmp_path: Path, dv: str, verify_status: int, dv_status: int = 0) -> dict:
    """Run install.sh's sign block with a fake `codesign` on PATH."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    calls = tmp_path / "calls.log"
    (tmp_path / "dv.txt").write_text(dv)
    fake = bindir / "codesign"
    fake.write_text(f"""#!/bin/bash
echo "$*" >> {calls}
case "$1" in
  -dv) cat {tmp_path / 'dv.txt'} >&2; exit {dv_status} ;;
  --verify) exit {verify_status} ;;
  *) exit 0 ;;
esac
""")
    fake.chmod(0o755)
    app = tmp_path / "Neo.app"
    (app / "Contents").mkdir(parents=True, exist_ok=True)
    script = "set -euo pipefail\nDEST=" + json.dumps(str(app)) + "\n" + _install_sign_block()
    env = dict(os.environ, PATH=f"{bindir}:{os.environ.get('PATH', '/usr/bin:/bin')}")
    p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, timeout=60)
    assert p.returncode == 0, p.stderr
    lines = calls.read_text().splitlines() if calls.exists() else []
    return {"out": p.stdout, "calls": lines,
            "signed": [l for l in lines if "--sign" in l.split()]}


def test_install_sh_keeps_a_developer_id_bundle(tmp_path: Path) -> None:
    r = _run_install_sign(tmp_path, _DV_DEVID, 0)
    assert r["signed"] == [], r
    assert "keeping it" in r["out"]
    assert r["calls"][0].startswith("-dv --verbose=2"), r["calls"]
    assert r["calls"][1].startswith("--verify --deep --strict"), r["calls"]


@pytest.mark.parametrize("dv,verify,dv_status", [
    (_DV_DEVID, 1, 0),                                     # broken seal
    (_DV_ADHOC, 0, 0),                                     # today's ad-hoc build
    ("code object is not signed at all", 1, 1),            # unsigned (Linux-packaged)
    (_DV_APPLE_DEV, 0, 0),                                 # dev cert, not a release signature
    (_DV_DEVID.replace("TeamIdentifier=ABCDE12345", "TeamIdentifier=not set"), 0, 0),
    (_DV_DEVID + "Signature=adhoc\n", 0, 0),
    ("", 0, 0),
])
def test_install_sh_adhoc_signs_everything_else(tmp_path: Path, dv: str, verify: int,
                                                dv_status: int) -> None:
    r = _run_install_sign(tmp_path, dv, verify, dv_status)
    assert "local ad-hoc signature" in r["out"], r
    assert any(l.startswith("--force --deep --sign -") for l in r["signed"]), r["signed"]


@node
def test_install_sh_and_updater_agree_on_what_to_keep(tmp_path: Path) -> None:
    cases = [[_DV_DEVID, 0], [_DV_DEVID, 1], [_DV_ADHOC, 0], [_DV_APPLE_DEV, 0],
             [_DV_DEVID + "Signature=adhoc\n", 0], ["", 0]]
    js = _sign_decisions(cases)
    for i, ((dv, st), j) in enumerate(zip(cases, js)):
        d = tmp_path / f"c{i}"
        d.mkdir()
        sh_keeps = _run_install_sign(d, dv, st)["signed"] == []
        assert sh_keeps is j["keep"], (i, sh_keeps, j)


# --- A Developer ID install is never downgraded by an update -----

_DV_DEVID_OTHER = _DV_DEVID.replace("(ABCDE12345)", "(ZZZZZ99999)").replace(
    "TeamIdentifier=ABCDE12345", "TeamIdentifier=ZZZZZ99999")


def _update_decisions(cases: list) -> list:
    p = subprocess.run(["node", "-e", """
const b = require(process.argv[1]);
const cases = JSON.parse(process.argv[2]);
console.log(JSON.stringify(cases.map(([sdv, sv, rdv, rv, down]) => {
  const d = b.macUpdateSignDecision({ app: '/A/Neo.app', bundleId: 'com.neo.desktop',
    stagedDv: sdv, stagedVerify: sv, runningDv: rdv, runningVerify: rv, allowDowngrade: down });
  return { action: d.action, steps: d.steps.length, reason: d.reason };
})));""", str(BUNDLE_JS), json.dumps(cases)], capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


@node
def test_update_sign_decision_matrix() -> None:
    out = _update_decisions([
        [_DV_DEVID, 0, _DV_DEVID, 0, False],          # 0 signed -> signed, same team: keep
        [_DV_DEVID, 0, _DV_ADHOC, 0, False],          # 1 ad-hoc install takes a signed update: keep
        [_DV_ADHOC, 0, _DV_DEVID, 0, False],          # 2 signed install, ad-hoc update: REFUSE
        ["code object is not signed at all", 1, _DV_DEVID, 0, False],  # 3 unsigned update: REFUSE
        [_DV_DEVID, 1, _DV_DEVID, 0, False],          # 4 update's seal broken: REFUSE
        [_DV_DEVID_OTHER, 0, _DV_DEVID, 0, False],    # 5 another team: REFUSE
        [_DV_ADHOC, 0, _DV_DEVID, 0, True],           # 6 explicit downgrade: ad hoc
        [_DV_ADHOC, 0, _DV_ADHOC, 0, False],          # 7 ad-hoc fleet today: ad hoc
        [_DV_ADHOC, 0, _DV_DEVID, 1, False],          # 8 running seal broken: nothing to keep
        ["", 0, "", 0, False],                        # 9 codesign said nothing: ad hoc
    ])
    assert out[0] == {"action": "keep", "steps": 0, "reason": None}
    assert out[1] == {"action": "keep", "steps": 0, "reason": None}
    for i in (2, 3, 4):
        assert out[i]["action"] == "refuse" and out[i]["steps"] == 0, (i, out[i])
        assert "ABCDE12345" in out[i]["reason"] and "not" in out[i]["reason"]
    assert out[5]["action"] == "refuse" and "ZZZZZ99999" in out[5]["reason"]
    assert out[6]["action"] == "adhoc" and out[6]["steps"] == 2 and "downgrading" in out[6]["reason"]
    for i in (7, 8, 9):
        assert out[i] == {"action": "adhoc", "steps": 2, "reason": None}, (i, out[i])


@node
def test_signature_label_for_heartbeat() -> None:
    p = subprocess.run(["node", "-e", """
const b = require(process.argv[1]);
console.log(JSON.stringify(JSON.parse(process.argv[2]).map(b.macSignatureLabel)));""",
        str(BUNDLE_JS), json.dumps([_DV_DEVID, _DV_ADHOC, "code object is not signed at all", "", _DV_APPLE_DEV])],
        capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout) == ["developer-id:ABCDE12345", "adhoc", "unsigned", "unknown", "other"]


def _swap_with_signatures(tmp_path: Path, staged_dv: str, running_dv: str, env_down: bool = False) -> dict:
    apps = tmp_path / "Applications"
    root = _mac_app(apps, "Neo", marker="old")
    staging = tmp_path / "staging"
    staged = _mac_app(staging, "Neo", marker="new")
    (staged / "Contents" / "Info.plist").write_text(
        "<plist><dict><key>CFBundleIdentifier</key><string>com.neo.desktop</string></dict></plist>")
    return _run(
        f"""
        const STAGED = {json.dumps(str(staging / "Neo.app"))};
        const DV = {{ [STAGED]: {json.dumps(staged_dv)}, [{json.dumps(str(root))}]: {json.dumps(running_dv)} }};
        global.__codesignOut = (args) => args[0] === '-dv' ? {{ status: 0, stderr: DV[args[2]] || '' }} : null;
        if ({json.dumps(env_down)}) process.env.NEO_DESKTOP_ALLOW_SIGNATURE_DOWNGRADE = '1';
        const updater = require(process.env.UPDATER_JS);
        try {{
          out.ok = await updater.installMacSwap({json.dumps(str(root))},
            {json.dumps(str(staging))}, {json.dumps(str(tmp_path / "x.tgz"))}, '0.9.5', log);
        }} catch (e) {{ out.err = String(e.message); }}
        out.signs = out.synced.filter((c) => c.cmd === 'codesign' && c.args.includes('--sign')).length;
        out.moved = out.synced.filter((c) => c.cmd === 'mv').length;
        """,
        tmp_path,
        platform="darwin",
    )


@node
def test_devid_install_refuses_an_adhoc_update_and_keeps_running(tmp_path: Path) -> None:
    out = _swap_with_signatures(tmp_path, _DV_ADHOC, _DV_DEVID)
    assert "ok" not in out and "Developer ID signed (team ABCDE12345)" in out["err"]
    assert out["signs"] == 0 and out["moved"] == 0 and out["relaunched"] == []
    # The signed app is still the installed one.
    assert (tmp_path / "Applications" / "Neo.app" / "Contents" / "MacOS" / "Neo").read_text() == "old"


@node
def test_devid_install_takes_a_devid_update_untouched(tmp_path: Path) -> None:
    out = _swap_with_signatures(tmp_path, _DV_DEVID, _DV_DEVID)
    assert out.get("ok") is True and out["signs"] == 0 and out["moved"] >= 2
    assert any("keeping it (no ad-hoc re-sign)" in l for l in out["log"])
    assert (tmp_path / "Applications" / "Neo.app" / "Contents" / "MacOS" / "Neo").read_text() == "new"


@node
def test_adhoc_fleet_still_updates_remotely(tmp_path: Path) -> None:
    """The remote update path for today's ad-hoc installs is unchanged."""
    out = _swap_with_signatures(tmp_path, _DV_ADHOC, _DV_ADHOC)
    assert out.get("ok") is True and out["signs"] == 2 and len(out["relaunched"]) == 1


@node
def test_signature_downgrade_needs_the_explicit_env(tmp_path: Path) -> None:
    out = _swap_with_signatures(tmp_path, _DV_ADHOC, _DV_DEVID, env_down=True)
    assert out.get("ok") is True and out["signs"] == 2
    assert any("downgrading Developer ID" in l for l in out["log"])


@node
def test_other_team_update_is_refused(tmp_path: Path) -> None:
    out = _swap_with_signatures(tmp_path, _DV_DEVID_OTHER, _DV_DEVID)
    assert "ZZZZZ99999" in out["err"] and out["moved"] == 0


def test_publish_warns_when_macos_archives_are_not_developer_id() -> None:
    sh = (REPO / "tools" / "publish_desktop.sh").read_text()
    assert 'if [ "$SIGN_MODE" != "developer-id" ]' in sh and "REFUSE this update" in sh
    assert "they re-sign on the Mac" not in sh
