"""The desktop bridge works on Windows, not just macOS.

Windows was a declared-but-dead target: the updater hard-returned off darwin,
the profile-owner recovery was a pkill that no-oped on win32, and the default
Program Files fallback was missing its drive colon. These drive the REAL
desktop/*.js under node (same harness as test_desktop_auto_update.py) with
``process.platform`` faked to win32.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
UPDATER_JS = REPO / "desktop" / "updater.js"
BRIDGE_JS = REPO / "desktop" / "bridge.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None or not UPDATER_JS.exists(),
    reason="node (or desktop/*.js) not available",
)

HARNESS = """
const Module = require('module');
const origLoad = Module._load;
const spawned = [];
const electronStub = {
  app: { getVersion: () => '0.5.0', relaunch: () => {}, exit: () => {} },
  BrowserWindow: { getAllWindows: () => [] }
};
const cpStub = {
  spawn: (cmd, args, opts) => {
    spawned.push({ cmd, args, opts: opts || {} });
    return { on: () => {}, unref: () => {}, stdout: { on: () => {} }, stderr: { on: () => {} }, kill: () => {} };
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
            "UPDATER_JS": str(UPDATER_JS),
            "BRIDGE_JS": str(BRIDGE_JS),
            "HOME": str(tmp_path),
            "PATH": f"{Path(shutil.which('node')).parent}:/usr/bin:/bin",
        },
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip().splitlines()[-1])


def test_manifest_asset_is_picked_per_platform(tmp_path: Path) -> None:
    """win32 reads manifest.win; a mac-only manifest means NO update — a
    Windows box must never chase a release that has no Windows build."""
    out = _run(
        """
        const updater = require(process.env.UPDATER_JS);
        out.macOnly = updater.assetUrlFor({ version: '9.9.9',
          mac: { x64: '/static/desktop/Echo-9.9.9-x64.tgz' } });
        out.win = updater.assetUrlFor({ version: '9.9.9',
          win: { x64: '/static/desktop/Echo-9.9.9-win-x64.tgz' } });
        """,
        tmp_path,
    )
    assert out["macOnly"] is None
    assert out["win"] == "/static/desktop/Echo-9.9.9-win-x64.tgz"


def test_install_root_is_the_exe_dir_and_dev_mode_is_skipped(tmp_path: Path) -> None:
    out = _run(
        """
        const updater = require(process.env.UPDATER_JS);
        // Dev mode: electron's own binary — never swap that.
        Object.defineProperty(process, 'execPath',
          { value: '/opt/dev/node_modules/electron/dist/electron', configurable: true });
        out.dev = updater.installRoot();
        // Installed: …/Programs/Echo/Echo.exe (posix separators so the
        // linux-node path module resolves; semantics are identical).
        Object.defineProperty(process, 'execPath',
          { value: '/Users/x/Programs/Echo/Echo.exe', configurable: true });
        out.installed = updater.installRoot();
        """,
        tmp_path,
    )
    assert out["dev"] is None
    assert out["installed"] == "/Users/x/Programs/Echo"


def test_checkonce_on_windows_sees_a_win_release(tmp_path: Path) -> None:
    """checkOnce no longer hard-returns off darwin: with a win asset in the
    manifest a Windows install learns about the update; without one it stays
    quiet instead of advertising an uninstallable version."""
    # The app has no built-in server: it checks the one it is configured for.
    (tmp_path / ".echo-desktop").mkdir()
    (tmp_path / ".echo-desktop" / "config.json").write_text(
        json.dumps({"serverBase": "https://neo.example.com"}))
    out = _run(
        """
        // As an app with no update key, whatever keys this repo pins: signed
        // lists have their own tests.
        const fs = require('fs');
        const read = fs.readFileSync;
        fs.readFileSync = (p, ...a) => {
          if (/update_pubkey/.test(String(p))) throw new Error('not pinned');
          return read(p, ...a);
        };
        const updater = require(process.env.UPDATER_JS);
        Object.defineProperty(process, 'execPath',
          { value: '/Users/x/Programs/Echo/Echo.exe', configurable: true });
        let manifest = { version: '9.9.9',
          win: { x64: '/static/desktop/Echo-9.9.9-win-x64.tgz' } };
        global.fetch = async () => ({ ok: true, json: async () => manifest,
                                  text: async () => JSON.stringify(manifest) });
        out.withWin = await updater.checkOnce(log);
        manifest = { version: '9.9.9', mac: { x64: '/static/desktop/x.tgz' } };
        out.macOnly = await updater.checkOnce(log);
        out.availableAfterMacOnly = updater.getState().available;
        """,
        tmp_path,
    )
    assert out["withWin"] == "9.9.9"
    assert out["macOnly"] is None
    assert out["availableAfterMacOnly"] is None


def test_clear_profile_owner_kills_via_powershell_on_windows(tmp_path: Path) -> None:
    """The 'owner has no debug port' recovery used to be a deliberate no-op on
    win32, which made that loop unbreakable there. Now it stops the profile's
    chrome.exe via CIM — matched on the dedicated Neo profile dir, exactly as
    narrow as the mac pkill."""
    out = _run(
        """
        const { Bridge } = require(process.env.BRIDGE_JS);
        const b = new Bridge();
        b.on('log', log);
        b._clearProfileOwner();
        """,
        tmp_path,
        stub_child_process=True,
    )
    assert out["spawned"], "expected a kill to be attempted on win32"
    call = out["spawned"][0]
    assert "powershell" in call["cmd"].lower()
    joined = " ".join(call["args"])
    assert "chrome.exe" in joined
    assert ".neo-desktop" in joined  # scoped to the Neo profile, not all Chrome


def test_program_files_fallback_has_the_drive_colon() -> None:
    """Regression pin: the win32 fallback read C\\Program Files (no colon), a
    path that can never exist, since the first Windows branch was written."""
    src = BRIDGE_JS.read_text()
    assert "C:\\\\Program Files" in src
    assert "C\\\\Program Files'" not in src


def test_the_swap_shuts_the_bridge_down_before_it_exits(tmp_path: Path) -> None:
    """app.exit() skips 'before-quit', so nothing used to stop the bridge on
    an update. Its Chrome and cloudflared then outlived the app and — spawned
    from the install folder — held it open against the swap's rename, which
    rolled every Windows update back to the version it started on.
    The updater now runs the shutdown itself, BEFORE the script
    that does the moving is even launched."""
    root = tmp_path / "Programs" / "Echo"
    root.mkdir(parents=True)
    (root / "Echo.exe").write_text("x")
    staging = tmp_path / "staging"
    (staging / "Echo").mkdir(parents=True)
    (staging / "Echo" / "Echo.exe").write_text("x")
    out = _run(
        f"""
        const updater = require(process.env.UPDATER_JS);
        const order = [];
        updater.onBeforeSwapExit(async () => {{ order.push('shutdown'); }});
        const realExit = require('electron').app.exit;
        require('electron').app.exit = () => order.push('exit');
        await updater.installWinSwap({json.dumps(str(root))},
          {json.dumps(str(staging))}, {json.dumps(str(tmp_path / 'x.tgz'))},
          '9.9.9', log);
        order.push('spawned:' + out.spawned.length);
        out.order = order;
        """,
        tmp_path,
        stub_child_process=True,
    )
    # Shutdown first, then the script, then the exit. Any other order leaves
    # live children holding the directory when the move runs.
    assert out["order"][0] == "shutdown"
    assert out["order"].index("exit") == len(out["order"]) - 2
    assert out["spawned"], "the swap script was never launched"


def test_the_swap_script_is_bounded_logged_and_hidden(tmp_path: Path) -> None:
    """Three things the old script could not do: stop waiting, say why it
    failed, and stay off the screen. `windowsHide` is ignored for a DETACHED
    child, so the wait loop ran in a visible console that a click (QuickEdit
    is on by default) silently pauses — which is what the user sees as 'the
    update hangs'."""
    root = tmp_path / "Programs" / "Echo"
    root.mkdir(parents=True)
    (root / "Echo.exe").write_text("x")
    staging = tmp_path / "staging"
    (staging / "Echo").mkdir(parents=True)
    (staging / "Echo" / "Echo.exe").write_text("x")
    out = _run(
        f"""
        const fs = require('fs');
        const updater = require(process.env.UPDATER_JS);
        await updater.installWinSwap({json.dumps(str(root))},
          {json.dumps(str(staging))}, {json.dumps(str(tmp_path / 'x.tgz'))},
          '9.9.9', log);
        const dir = require('path').join(process.env.HOME, '.neo-desktop', 'updates');
        out.cmd = fs.readFileSync(require('path').join(dir, 'swap-9.9.9.cmd'), 'utf8');
        out.vbs = fs.readFileSync(require('path').join(dir, 'swap-9.9.9.vbs'), 'utf8');
        """,
        tmp_path,
        stub_child_process=True,
    )
    cmd = out["cmd"]
    # Bounded: the wait gives up and forces the process rather than spinning
    # for the rest of the session.
    assert "GEQ 60" in cmd and "taskkill /F /PID" in cmd
    # Retries the rename — a lock can be transient (AV, indexer, a child the
    # OS has not finished reaping).
    assert "LSS 10" in cmd and ":moveaside" in cmd
    # Leaves its reason where the NEXT launch can find it.
    assert "swap-failed.txt" in cmd
    # Runs hidden, with its output in a log.
    assert out["vbs"].rstrip().endswith(", 0, False")
    assert "swap-9.9.9.log" in out["vbs"]
    launch = out["spawned"][-1]
    assert "wscript" in launch["cmd"].lower()


def test_a_failed_swap_is_reported_by_the_next_launch(tmp_path: Path) -> None:
    """The script runs after this process is gone, so its failure has nobody
    to tell. It writes the reason to disk; the build that comes up next reads
    it into update state, which is what puts it on the heartbeat instead of
    leaving the server to infer a loop from a version that never moves."""
    updates = tmp_path / ".echo-desktop" / "updates"
    updates.mkdir(parents=True)
    (updates / "swap-failed.txt").write_text(
        "Update to 0.6.5 failed: the install folder was locked by another process.\n"
    )
    out = _run(
        """
        const updater = require(process.env.UPDATER_JS);
        out.error = updater.getState().error;
        """,
        tmp_path,
    )
    assert "locked by another process" in (out["error"] or "")


def test_long_lived_children_do_not_start_in_the_install_folder(tmp_path: Path) -> None:
    """Chrome and cloudflared inherited Neo's cwd, which on an installed
    Windows build IS the folder the updater has to rename. Giving them a
    neutral directory means a child that outlives us can no longer block the
    swap on its own."""
    out = _run(
        """
        const { Bridge } = require(process.env.BRIDGE_JS);
        const b = new Bridge();
        b.on('log', log);
        b.running = true;
        // The spawns are synchronous; the waits that follow them are not, and
        // this test has no interest in them. Neutralise the long timers so
        // neither launch keeps the loop alive for its full timeout.
        const realTimeout = global.setTimeout;
        global.setTimeout = (fn, ms) =>
          ms >= 1000 ? { unref() {}, ref() {} } : realTimeout(fn, ms);
        // /bin/true stands in for both binaries: these assert the OPTIONS
        // the spawn is given, not what the child does.
        // The tunnel fronts the CDP gate; pretend one is up.
        b.gatePort = 4321;
        b._launchTunnel({ cloudflaredPath: '/bin/true',
                          serverBase: 'http://localhost' }).catch(() => {});
        await b._launchChrome({ chromePath: '/bin/true' })
          .catch(() => {});
        global.setTimeout = realTimeout;
        out.cwds = out.spawned.map((s) => s.opts.cwd);
        """,
        tmp_path,
        stub_child_process=True,
    )
    assert len(out["cwds"]) >= 2, "expected cloudflared and Chrome to be spawned"
    for cwd in out["cwds"]:
        assert cwd, "a long-lived child was spawned with an inherited cwd"
        assert ".echo-desktop" in cwd or "tmp" in cwd
