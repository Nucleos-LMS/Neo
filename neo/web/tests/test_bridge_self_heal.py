"""The bridge Chrome heals itself, and Neo can heal it remotely.

WHAT BROKE (Avery's Mac mini, app 0.8.5). The bridge Chrome
crashed at ~10:28 PM PST and every relaunch after that died with
"Chrome exited before its pipe answered (code=null signal=SIGABRT)". The
bridge relaunched the SAME profile forever (or gave up after a failed
start), and nothing on the server could reach in and fix it: the whole point
of a remote tunnel, defeated by a crash-prone profile on a machine no one was
sitting at.

Desktop app 0.8.8:
  * a failed launch keeps the bridge ON and recovering (backoff 5s doubling
    to a 5 minute cap, never giving up);
  * a failure streak climbs a ladder, each rung once per streak:
    clear Singleton locks (3) -> drop crash-prone state (5) -> fresh profile
    with a dated backup (7);
  * every step is logged and reported on the heartbeat (bridge.recovery);
  * Neo can send restart_browser / reset_browser_profile / relaunch_app on
    the heartbeat reply, each id run once.

These run the REAL desktop/bridge.js under node with _bringUp stubbed (so no
browser starts) and `pkill` a recorder on PATH.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
BRIDGE_JS = REPO / "desktop" / "bridge.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(
    NODE is None or not BRIDGE_JS.exists(),
    reason="node (or desktop/bridge.js) not available",
)

PKILL = r"""#!/bin/sh
printf '%s\n' "$*" >> "$PKILL_LOG"
exit 0
"""

HARNESS = r"""
const fs = require('fs');
const path = require('path');
const { Bridge, CRASH_PRONE_PATHS, SINGLETON_FILES } = require(process.env.BRIDGE_JS);
const config = require(path.join(path.dirname(process.env.BRIDGE_JS), 'config.js'));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const P = config.CHROME_PROFILE_DIR;

function seedProfile() {
  fs.mkdirSync(path.join(P, 'Default'), { recursive: true });
  fs.writeFileSync(path.join(P, 'Default', 'Cookies'), 'keep-me');
  fs.writeFileSync(path.join(P, 'Local State'), '{}');
  for (const rel of CRASH_PRONE_PATHS) {
    fs.mkdirSync(path.dirname(path.join(P, rel)), { recursive: true });
    fs.mkdirSync(path.join(P, rel), { recursive: true });
    fs.writeFileSync(path.join(P, rel, 'x'), 'junk');
  }
  for (const f of SINGLETON_FILES) {
    try { fs.symlinkSync('host-123', path.join(P, f)); } catch (_e) {}
  }
}
const exists = (p) => { try { fs.lstatSync(p); return true; } catch (_e) { return false; } };

const scenario = process.env.SCENARIO;
const out = { profileDir: P };
const b = new Bridge();
b._restartFirstMs = 10;
b._restartCapMs = 40;
b._log = ((orig) => (m) => { (out.log = out.log || []).push(String(m)); })(b._log);
b._emitStatus = () => {};
b._heartbeatOnce = async () => {};
b._startActivityWatch = () => {};
b._stopActivityWatch = () => {};

(async () => {
  seedProfile();
  if (scenario === 'ladder') {
    // Fail the first FAILS bring-ups, then come up.
    const FAILS = Number(process.env.FAILS || 8);
    let calls = 0;
    out.delays = [];
    const origSched = b._scheduleRestart.bind(b);
    b._scheduleRestart = (r) => { origSched(r); out.delays.push(b._restartAt ? b._restartAt - Date.now() : 0); };
    out.snapshots = [];
    b._bringUp = async () => {
      calls += 1;
      out.snapshots.push({
        call: calls,
        fails: b._chromeFails,
        steps: Array.from(b._stepsDone),
        locks: SINGLETON_FILES.filter((f) => exists(path.join(P, f))).length,
        crashState: CRASH_PRONE_PATHS.filter((r) => exists(path.join(P, r))).length,
        cookies: exists(path.join(P, 'Default', 'Cookies')),
      });
      if (calls <= FAILS) throw new Error('Chrome exited before its pipe answered (code=null signal=SIGABRT)');
    };
    b.running = true;
    b._noteChromeFailure('Chrome exited before its pipe answered (code=null signal=SIGABRT)');
    out.firstRecovery = b._recoveryView();
    b._scheduleRestart('start-failed');
    const deadline = Date.now() + 20000;
    while (calls <= FAILS && Date.now() < deadline) await sleep(20);
    await sleep(50);
    out.calls = calls;
    out.recoveryAfter = b.recovery;
    out.lastRecoveryBeforeUp = out.snapshots.length ? out.snapshots[out.snapshots.length - 1] : null;
    out.backups = fs.readdirSync(path.dirname(P)).filter((n) => n.startsWith(path.basename(P) + '.broken-'));
    out.recoveryDirs = exists(path.join(config.CONFIG_DIR, 'chrome-recovery'))
      ? fs.readdirSync(path.join(config.CONFIG_DIR, 'chrome-recovery')) : [];
    out.stillRestarting = b._restarting;
    b.running = false; b._clearRestartTimer();
  } else if (scenario === 'healthy-reset') {
    b._healthyMs = 30;
    b._chromeFails = 4;
    b._stepsDone.add('clear-locks');
    b.recovery = { state: 'recovering', failures: 4 };
    b._armHealthyTimer();
    await sleep(120);
    out.fails = b._chromeFails; out.recovery = b.recovery; out.steps = Array.from(b._stepsDone);
  } else if (scenario === 'backoff') {
    b._restartFirstMs = 5000; b._restartCapMs = 300000;
    out.delays = [];
    for (let i = 0; i < 10; i++) out.delays.push(b._nextRestartDelay());
  } else if (scenario === 'commands') {
    let ups = 0;
    b._bringUp = async () => { ups += 1; };
    b.running = true;
    out.r1 = await b.handleCommand({ id: 'c1', cmd: 'restart_browser' });
    out.dup = await b.handleCommand({ id: 'c1', cmd: 'restart_browser' });
    out.upsAfterRestart = ups;
    out.r2 = await b.handleCommand({ id: 'c2', cmd: 'reset_browser_profile', args: {} });
    out.afterSoftReset = {
      cookies: exists(path.join(P, 'Default', 'Cookies')),
      crashState: CRASH_PRONE_PATHS.filter((r) => exists(path.join(P, r))).length,
      locks: SINGLETON_FILES.filter((f) => exists(path.join(P, f))).length,
    };
    seedProfile();
    out.r3 = await b.handleCommand({ id: 'c3', cmd: 'reset_browser_profile', args: { full: true } });
    out.afterFullReset = { profileExists: exists(P),
      backups: fs.readdirSync(path.dirname(P)).filter((n) => n.startsWith(path.basename(P) + '.broken-')).length };
    out.r4 = await b.handleCommand({ id: 'c4', cmd: 'format_disk' });
    let relaunched = 0;
    b._onRelaunchApp = async () => { relaunched += 1; };
    out.r5 = await b.handleCommand({ id: 'c5', cmd: 'relaunch_app' });
    out.relaunched = relaunched;
    out.savedCommand = config.load().lastRemoteCommand;
    out.upsTotal = ups;
    out.lastCommand = b.lastCommand;
    b.running = false;
  } else if (scenario === 'restart-fails') {
    b._bringUp = async () => { throw new Error('boom'); };
    b.running = true;
    out.r = await b.handleCommand({ id: 'x1', cmd: 'restart_browser' });
    out.recovering = !!b._restarting;
    out.recovery = b._recoveryView();
    b.running = false; b._clearRestartTimer();
  }
  console.log('RESULT ' + JSON.stringify(out));
  setTimeout(() => process.exit(0), 50);
})().catch((e) => { console.error(e); process.exit(1); });
"""


def _run(tmp_path: Path, scenario: str, **extra) -> dict:
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    pk = fakebin / "pkill"
    pk.write_text(PKILL)
    pk.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "HOME": str(home),
        "PATH": f"{fakebin}:{Path(NODE).parent}:/usr/bin:/bin",
        "BRIDGE_JS": str(BRIDGE_JS),
        "PKILL_LOG": str(tmp_path / "pkill.log"),
        "SCENARIO": scenario,
        **{k: str(v) for k, v in extra.items()},
    }
    res = subprocess.run([NODE, "-e", HARNESS], capture_output=True, text=True,
                         timeout=60, env=env)
    line = [ln for ln in res.stdout.splitlines() if ln.startswith("RESULT ")]
    assert line, f"no result\nstdout={res.stdout[-3000:]}\nstderr={res.stderr[-3000:]}"
    out = json.loads(line[-1][len("RESULT "):])
    log = tmp_path / "pkill.log"
    out["pkills"] = log.read_text().splitlines() if log.exists() else []
    return out


def test_the_sigabrt_loop_climbs_the_ladder_and_comes_back(tmp_path):
    """Eight failed launches in a row: locks, crash state, then a fresh
    profile, and the ninth launch comes up. It never gives up on the way."""
    out = _run(tmp_path, "ladder", FAILS=8)
    assert out["calls"] == 9, out.get("log")
    snaps = {s["call"]: s for s in out["snapshots"]}
    # streak 1-2: just relaunch, the profile is untouched.
    assert snaps[1]["steps"] == [] and snaps[1]["locks"] > 0 and snaps[1]["cookies"]
    # streak 3: locks cleared, state still there.
    assert "clear-locks" in snaps[2]["steps"] or "clear-locks" in snaps[3]["steps"]
    later = [s for s in out["snapshots"] if "clear-locks" in s["steps"]]
    assert later and later[0]["locks"] == 0
    # streak 5: crash-prone state dropped, the cookies (sign-ins) kept.
    drop = [s for s in out["snapshots"] if "drop-crash-state" in s["steps"]]
    assert drop and drop[0]["crashState"] == 0 and drop[0]["cookies"] is True
    assert "fresh-profile" not in drop[0]["steps"]
    # streak 7: fresh profile, old one kept as a dated backup.
    fresh = [s for s in out["snapshots"] if "fresh-profile" in s["steps"]]
    assert fresh and fresh[0]["cookies"] is False
    assert len(out["backups"]) == 1
    assert len(out["recoveryDirs"]) == 1, "dropped state is moved aside, not destroyed"
    # stray profile Chrome was killed, targeting ONLY the Neo profile dir
    assert out["pkills"] and all(p == f"-9 -f {out['profileDir']}" for p in out["pkills"]), out["pkills"]
    # Each rung once per streak.
    assert sum(1 for ln in out["log"] if "FRESH browser profile" in ln) == 1
    assert out["stillRestarting"] is False


def test_failures_are_reported_for_the_server(tmp_path):
    out = _run(tmp_path, "ladder", FAILS=8)
    first = out["firstRecovery"]
    assert first["state"] == "recovering" and first["failures"] == 1
    assert "SIGABRT" in first["reason"]
    assert any("Self-heal" in ln for ln in out["log"])
    assert any("Recovering bridge" in ln for ln in out["log"])


def test_backoff_doubles_to_a_cap_and_never_stops(tmp_path):
    out = _run(tmp_path, "backoff")
    assert out["delays"][:4] == [5000, 10000, 20000, 40000]
    assert max(out["delays"]) == 300000
    assert out["delays"][-1] == 300000, "capped, still retrying"


def test_a_healthy_minute_resets_the_streak(tmp_path):
    out = _run(tmp_path, "healthy-reset")
    assert out["fails"] == 0 and out["recovery"] is None and out["steps"] == []


def test_remote_commands_run_once_and_report(tmp_path):
    out = _run(tmp_path, "commands")
    assert out["r1"]["ok"] is True and out["r1"]["cmd"] == "restart_browser"
    assert out["dup"] is None, "a command id runs once"
    assert out["upsAfterRestart"] == 1
    assert out["r2"]["ok"] is True
    assert out["afterSoftReset"] == {"cookies": True, "crashState": 0, "locks": 0}
    assert out["r3"]["ok"] is True
    assert out["afterFullReset"]["backups"] == 1
    assert out["r4"]["ok"] is False and "unknown command" in out["r4"]["error"]
    assert out["r5"]["ok"] is True and out["relaunched"] == 1
    assert out["savedCommand"]["id"] == "c5", "the relaunched process reports it"
    assert out["upsTotal"] == 3


def test_a_failed_remote_restart_keeps_recovering(tmp_path):
    out = _run(tmp_path, "restart-fails")
    assert out["r"]["ok"] is False and "boom" in out["r"]["error"]
    assert out["recovering"] is True, "a failed restart must schedule the next try"
    assert out["recovery"]["failures"] == 1
