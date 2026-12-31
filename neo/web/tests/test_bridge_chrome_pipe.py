"""The bridge only ever drives a Chrome it spawned itself, on a pipe.

History: once, a Chrome already holding ~/.echo-desktop/chrome-profile
made every launch print "Opening in existing browser session." and exit 0;
the bridge read that as a crash and restart-looped, killing cloudflared each
time. The fix then was to ADOPT whatever answered on 127.0.0.1:<port>.

Desktop app 0.8.0 seals the bridge: Chrome runs on --remote-debugging-pipe
with no TCP port, and a Chrome this process did not spawn is never adopted
(it would mean a debuggable port some other process opened). The hand-off
case is still not a crash:

  * an exit 0 within seconds is a hand-off, not a death: no restart loop;
  * the owner is cleared once (pkill / CIM, matching ONLY argv that names
    the dedicated Neo profile dir) and Chrome is launched again;
  * a second hand-off is a real failure, reported, not looped on;
  * a real crash after bring-up still restarts the bridge and drops the gate.

These run the REAL desktop/bridge.js under node against a shell stub that
either exits 0 (the hand-off) or execs a pipe-speaking fake Chrome; `pkill`
is a recorder on PATH. Nothing here launches a browser.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from neo.web.tests.fake_pipe_chrome import write_fake_chrome

REPO = Path(__file__).resolve().parents[3]
BRIDGE_JS = REPO / "desktop" / "bridge.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(
    NODE is None or not BRIDGE_JS.exists(),
    reason="node (or desktop/bridge.js) not available",
)

CHROME_SIM = r"""#!/bin/sh
n=$(cat "$SIM_COUNT" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "$SIM_COUNT"
printf '%s\n' "$*" >> "$SIM_ARGS"
case "$SIM_MODE" in
  handoff-once) [ "$n" -eq 1 ] && exit 0 ;;
  handoff-always) exit 0 ;;
  crash) exit 5 ;;
esac
exec "$PIPE_CHROME" "$@"
"""

PKILL = r"""#!/bin/sh
printf '%s\n' "$*" >> "$PKILL_LOG"
exit 0
"""

HARNESS = r"""
const path = require('path');
const { Bridge } = require(process.env.BRIDGE_JS);
const config = require(path.join(path.dirname(process.env.BRIDGE_JS), 'config.js'));
const b = new Bridge();
b.running = true;
b._ownerClearMs = 50;
b._cdpWaitMs = 4000;
const restarts = [];
b._scheduleRestart = (r) => restarts.push(r);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const out = { restarts, profileDir: config.CHROME_PROFILE_DIR };
(async () => {
  const cfg = { chromePath: process.env.CHROME_SIM };
  try {
    await b._launchChrome(cfg);
    out.up = true;
  } catch (e) {
    out.up = false;
    out.error = String(e && e.message || e);
    out.handedOff = !!(e && e.handedOff);
  }
  out.gateUp = !!b.gatePort;
  out.tokenLen = (b._gateToken || '').length;
  if (process.env.SCENARIO === 'crash-after-up' && out.up) {
    process.kill(b.chromeProc.pid, 'SIGKILL');
    await sleep(300);
    out.gateAfterCrash = b.gatePort; out.tokenAfterCrash = b._gateToken;
  }
  if (process.env.SCENARIO === 'stop' && out.up) {
    b.running = false;
    b._killProcs();
    await sleep(300);
    out.gateAfterStop = b.gatePort;
  }
  if (b.chromeProc) { b.running = false; b._killProcs(); }
  console.log('RESULT ' + JSON.stringify(out));
  setTimeout(() => process.exit(0), 100);
})().catch((e) => { console.error(e); process.exit(1); });
"""


def _run(tmp_path: Path, mode: str, scenario: str = "") -> dict:
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    pk = fakebin / "pkill"
    pk.write_text(PKILL)
    pk.chmod(0o755)
    sim = tmp_path / "chrome-sim"
    sim.write_text(CHROME_SIM)
    sim.chmod(0o755)
    pipe_chrome = write_fake_chrome(tmp_path / "pipe-chrome")
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "HOME": str(home),
        "PATH": f"{fakebin}:{Path(NODE).parent}:/usr/bin:/bin",
        "BRIDGE_JS": str(BRIDGE_JS),
        "CHROME_SIM": str(sim),
        "PIPE_CHROME": str(pipe_chrome),
        "SIM_MODE": mode,
        "SIM_COUNT": str(tmp_path / "count"),
        "SIM_ARGS": str(tmp_path / "args"),
        "PKILL_LOG": str(tmp_path / "pkill.log"),
        "SCENARIO": scenario,
    }
    res = subprocess.run([NODE, "-e", HARNESS], capture_output=True, text=True,
                         timeout=60, env=env)
    line = [ln for ln in res.stdout.splitlines() if ln.startswith("RESULT ")]
    assert line, f"no result\nstdout={res.stdout[-2000:]}\nstderr={res.stderr[-2000:]}"
    out = json.loads(line[-1][len("RESULT "):])
    out["spawns"] = int((tmp_path / "count").read_text().strip() or 0)
    out["args"] = (tmp_path / "args").read_text().splitlines()
    log = tmp_path / "pkill.log"
    out["pkills"] = log.read_text().splitlines() if log.exists() else []
    return out


def test_chrome_runs_on_a_pipe_behind_the_gate(tmp_path):
    out = _run(tmp_path, "ok")
    assert out["up"] and out["gateUp"]
    assert out["tokenLen"] == 43, "32 random bytes, base64url"
    assert out["spawns"] == 1 and out["pkills"] == []
    assert out["restarts"] == []
    argv = out["args"][0]
    assert "--remote-debugging-pipe" in argv
    assert "--remote-debugging-port" not in argv
    assert "--remote-debugging-address" not in argv


def test_an_instant_handoff_clears_the_owner_and_relaunches(tmp_path):
    """The loop: exit 0 in <1s is a hand-off. It must not restart
    the bridge; the owner is cleared ONCE and our own piped Chrome comes up."""
    out = _run(tmp_path, "handoff-once")
    assert out["up"] and out["gateUp"], out
    assert out["restarts"] == [], "a hand-off exit must not tear the bridge down"
    assert out["spawns"] == 2
    assert out["pkills"] == [f"-f {out['profileDir']}"], (
        "pkill must target ONLY the dedicated Neo profile dir"
    )


def test_a_persistent_handoff_fails_instead_of_looping(tmp_path):
    out = _run(tmp_path, "handoff-always")
    assert out["up"] is False and out["handedOff"] is True, out
    assert "handed off" in out["error"]
    assert out["spawns"] == 2, "one clear, one retry, then stop"
    assert len(out["pkills"]) == 1
    assert out["restarts"] == []
    assert out["gateUp"] is False, "no gate without a Chrome we hold the pipe to"


def test_a_crash_at_launch_is_not_a_handoff(tmp_path):
    out = _run(tmp_path, "crash")
    assert out["up"] is False and out["handedOff"] is False, out
    assert out["pkills"] == [], "a crash is not a profile owner to clear"
    assert out["spawns"] == 1


def test_a_real_crash_after_bringup_restarts_and_drops_the_gate(tmp_path):
    out = _run(tmp_path, "ok", "crash-after-up")
    assert out["up"]
    assert out["restarts"] == ["chrome-exit"]
    assert not out["gateAfterCrash"], "a dead Chrome's gate must close"
    assert out["tokenAfterCrash"] is None, "its token dies with it"


def test_a_deliberate_stop_does_not_restart(tmp_path):
    out = _run(tmp_path, "ok", "stop")
    assert out["up"]
    assert out["restarts"] == []
    assert not out["gateAfterStop"]


def test_nothing_adopts_a_foreign_chrome_or_opens_a_port():
    src = BRIDGE_JS.read_text()
    assert "_adoptChrome" not in src and "adopted-chrome-gone" not in src
    assert "--remote-debugging-port" not in src
    assert "remote-debugging-address" not in src
    # openWindow with the bridge off spawns a plain window: no debug flag at
    # all, so a window-open can never create a drivable owner.
    open_window = src.split("  openWindow() {", 1)[1].split("\n  }\n", 1)[0]
    assert "remote-debugging" not in open_window
