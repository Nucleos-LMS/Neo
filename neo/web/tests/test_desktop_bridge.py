"""The desktop bridge must survive a tunnel that won't come up.

The case: someone clicks "Start browser bridge" and leaves the computer
unattended. cloudflared exited without ever
printing a hostname, `_launchTunnel` rejected, `start()`'s catch called
`stop()` — so a perfectly healthy Chrome was killed and the bridge stayed
down, with nothing retrying it and the server told only
"cloudflared exited before a tunnel URL appeared", which names the symptom
and withholds the cause.

These drive the REAL desktop/bridge.js under node with a stub Chrome and a
stub cloudflared, so the behaviour is pinned in the file that ships.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from neo.web.tests.fake_pipe_chrome import FAKE_PIPE_CHROME

REPO = Path(__file__).resolve().parents[3]
BRIDGE_JS = REPO / "desktop" / "bridge.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None or not BRIDGE_JS.exists(),
    reason="node (or desktop/bridge.js) not available",
)

HARNESS = r"""
'use strict';
const fs = require('fs');
const http = require('http');
const path = require('path');

const HOME = process.env.HOME;
const CF_MODE = process.env.CF_MODE_FILE;
const out = { beats: [], phases: {} };

function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

async function main() {
  // A stand-in Echo server: collects the heartbeat bodies.
  const beats = [];
  const srv = http.createServer((req, res) => {
    let b = '';
    req.on('data', (d) => { b += d; });
    req.on('end', () => {
      try { beats.push(JSON.parse(b)); } catch (_e) { /* ignore */ }
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ ok: true, ttl: 75 }));
    });
  });
  await new Promise((r) => srv.listen(0, '127.0.0.1', r));
  const serverBase = 'http://127.0.0.1:' + srv.address().port;

  fs.mkdirSync(path.join(HOME, '.echo-desktop'), { recursive: true });
  fs.writeFileSync(path.join(HOME, '.echo-desktop', 'config.json'), JSON.stringify({
    serverBase,
    secret: 'test-secret',
    heartbeatMs: 400,
    chromePath: process.env.FAKE_CHROME,
    cloudflaredPath: process.env.FAKE_CF
  }));

  const { Bridge } = require(process.env.BRIDGE_JS);
  const bridge = new Bridge();
  bridge.on('log', (l) => { (out.log = out.log || []).push(l); });

  // PHASE 1 — the tunnel refuses to come up.
  let startThrew = false;
  await bridge.start().catch((e) => { startThrew = String(e && e.message || e); });
  await sleep(1200);
  out.phases.p1 = Object.assign({}, bridge.status(), {
    startThrew,
    chromePid: bridge.chromeProc ? bridge.chromeProc.pid : null
  });
  out.beats = beats.slice();

  // PHASE 2 — cloudflared starts working; nobody touches the app.
  fs.writeFileSync(CF_MODE, 'ok');
  const deadline = Date.now() + 12000;
  while (Date.now() < deadline && !bridge.tunnelUrl) await sleep(200);
  out.phases.p2 = Object.assign({}, bridge.status(), {
    chromePid: bridge.chromeProc ? bridge.chromeProc.pid : null
  });

  await bridge.stop();
  srv.close();
  console.log('RESULT ' + JSON.stringify(out));
  process.exit(0);
}

main().catch((e) => {
  console.log('RESULT ' + JSON.stringify({ harnessError: String(e && e.stack || e) }));
  process.exit(1);
});
"""

# Chrome speaks CDP on a pipe (fd 3/4) since 0.8.0; no port to bind.
FAKE_CHROME = FAKE_PIPE_CHROME

FAKE_CF = r"""#!/bin/bash
# Stands in for cloudflared. Mode file flips it from broken to working,
# the way a Cloudflare outage or an app update would.
if [ "$(cat "$CF_MODE_FILE")" = "ok" ]; then
  echo "+-----------------------+"
  echo "|  https://example-stub-tunnel.trycloudflare.com  |"
  exec sleep 300
else
  echo "failed to create tunnel: quick tunnels are disabled for this client version" >&2
  exit 1
fi
"""


@pytest.fixture(scope="module")
def run_bridge(tmp_path_factory) -> dict:
    tmp = tmp_path_factory.mktemp("bridge")
    home = tmp / "home"
    home.mkdir()
    chrome = tmp / "fake-chrome"
    chrome.write_text(FAKE_CHROME)
    chrome.chmod(0o755)
    cf = tmp / "fake-cloudflared"
    cf.write_text(FAKE_CF)
    cf.chmod(0o755)
    mode = tmp / "cf-mode"
    mode.write_text("fail")
    harness = tmp / "harness.js"
    harness.write_text(HARNESS)

    env = dict(os.environ)
    env.update(
        # These pin the quick-tunnel path (the 0.9.0 default is the relay).
        NEO_CDP_TRANSPORT="tunnel",
        HOME=str(home),
        CF_MODE_FILE=str(mode),
        FAKE_CHROME=str(chrome),
        FAKE_CF=str(cf),
        BRIDGE_JS=str(BRIDGE_JS),
    )
    proc = subprocess.run(
        ["node", str(harness)], env=env, capture_output=True, text=True, timeout=120
    )
    line = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT ")]
    assert line, f"harness produced no result\nstdout={proc.stdout[-2000:]}\nstderr={proc.stderr[-2000:]}"
    data = json.loads(line[-1][len("RESULT "):])
    assert "harnessError" not in data, data.get("harnessError")
    return data


def test_a_failed_tunnel_does_not_kill_the_bridge(run_bridge):
    """start() used to reject and stop() the bridge — Chrome and all."""
    p1 = run_bridge["phases"]["p1"]
    assert p1["startThrew"] is False, "a tunnel failure must not fail the bring-up"
    assert p1["running"] is True, "the user asked for the bridge; it stays wanted"
    assert p1["chromeUp"] is True, "Chrome had nothing to do with the tunnel failing"
    assert p1["chromePid"], "Chrome was killed by a tunnel failure"


def test_b_the_failure_says_why(run_bridge):
    """The cause lives in cloudflared's output, so the bridge keeps it."""
    p1 = run_bridge["phases"]["p1"]
    assert p1["tunnelUrl"] is None
    assert "quick tunnels are disabled" in (p1["bridgeError"] or ""), p1["bridgeError"]
    assert any("quick tunnels are disabled" in ln for ln in p1["tunnelLog"])


def test_c_the_heartbeat_carries_the_reason(run_bridge):
    """A bridge that won't come up is diagnosable from the server."""
    beats = run_bridge["beats"]
    assert beats, "the presence beat must keep running while the bridge is broken"
    last = beats[-1]
    assert "cdp_url" not in last, "a dead tunnel must never be advertised"
    assert last["bridge"]["running"] is True
    assert "quick tunnels are disabled" in (last["bridge"]["lastError"] or "")
    assert any("quick tunnels are disabled" in ln
               for ln in (last["bridge"].get("tunnelLog") or []))


def test_d_a_reachable_server_does_not_mask_the_bridge_fault(run_bridge):
    """lastError is the BRIDGE's fault, not the beat's transport."""
    p1 = run_bridge["phases"]["p1"]
    assert p1["beatError"] in (None, ""), (
        "beats were landing fine; a heartbeat field must not claim otherwise"
    )


def test_e_the_tunnel_comes_back_without_a_human(run_bridge):
    """Nobody clicked anything: the retry found the working cloudflared."""
    p2 = run_bridge["phases"]["p2"]
    assert p2["tunnelUrl"] == "https://example-stub-tunnel.trycloudflare.com", p2
    assert p2["chromePid"] == run_bridge["phases"]["p1"]["chromePid"], (
        "recovering the tunnel must not restart the person's browser"
    )


# --- the bridge the user turned on must survive a relaunch ------------------
#
# Someone starts the bridge and leaves the computer unattended. The app
# self-updates and relaunches itself, and the only thing that brought the
# bridge back on launch was an `autoStartBridge` preference that was never
# ticked — so every update, reboot or crash landed with the bridge off and
# nobody there to restart it. The choice the user DID make (clicking
# "Start browser bridge") was not persisted anywhere.

CONFIG_PROBE = r"""
'use strict';
const config = require(process.env.CONFIG_JS);
const out = {};
// Unpaired: nothing to publish, whatever else is set.
config.save({ secret: '', bridgeWanted: true, autoStartBridge: true });
out.unpaired = config.shouldStartBridge(config.load());
// Paired, never said either way (every config written before this change):
// the device was paired so Echo could drive a browser on it.
config.save({ secret: 's3cret', bridgeWanted: null, autoStartBridge: false });
out.pairedNeverSaid = config.shouldStartBridge(config.load());
out.defaultIsUnset = config.DEFAULTS.bridgeWanted === null;
// The user clicked "Stop": respected, and respected again next launch.
config.save({ bridgeWanted: false });
out.afterStop = config.shouldStartBridge(config.load());
out.stopPersisted = config.load().bridgeWanted === false;
// The user clicked "Start browser bridge".
config.save({ bridgeWanted: true });
out.afterStart = config.shouldStartBridge(config.load());
console.log('RESULT ' + JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def bridge_wanted(tmp_path_factory) -> dict:
    cfg_js = REPO / "desktop" / "config.js"
    if not cfg_js.exists():
        pytest.skip("desktop/config.js not available")
    tmp = tmp_path_factory.mktemp("cfg")
    home = tmp / "home"
    home.mkdir()
    probe = tmp / "probe.js"
    probe.write_text(CONFIG_PROBE)
    env = dict(os.environ, HOME=str(home), CONFIG_JS=str(cfg_js))
    proc = subprocess.run(
        ["node", str(probe)], env=env, capture_output=True, text=True, timeout=60
    )
    line = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT ")]
    assert line, f"probe produced no result\nstdout={proc.stdout}\nstderr={proc.stderr}"
    return json.loads(line[-1][len("RESULT "):])


def test_f_a_bridge_the_user_started_comes_back_after_a_relaunch(bridge_wanted):
    assert bridge_wanted["afterStart"] is True, (
        "the user started the bridge; a self-update relaunch must bring it back"
    )
    assert bridge_wanted["pairedNeverSaid"] is True, (
        "a paired device with no explicit choice runs its bridge — pairing IS "
        "the consent, and the owner is usually not in the room"
    )
    assert bridge_wanted["defaultIsUnset"] is True, (
        "the default must be UNSET, not False, or every existing config reads "
        "as a deliberate 'off' its owner never chose"
    )


def test_g_an_explicit_stop_is_never_overridden(bridge_wanted):
    assert bridge_wanted["afterStop"] is False, (
        "a user who stopped the bridge must not find it running again"
    )
    assert bridge_wanted["stopPersisted"] is True, "the choice must reach disk"
    assert bridge_wanted["unpaired"] is False, "an unpaired app has nothing to publish"


# --- a 429 from Cloudflare must slow the retries way down --------------------
#
# Alex's Windows VM: quick-tunnel provisioning answered 429
# (per-IP rate limit) and the 2-minute retry ladder hammered Cloudflare all
# night — every retry is itself a new tunnel-creation request, so the
# throttle never cleared. A rate-limited bridge must back off 15-60 minutes;
# every other failure keeps the fast ladder (pinned by test_e above).

HARNESS_429 = r"""
'use strict';
const fs = require('fs');
const http = require('http');
const path = require('path');

const HOME = process.env.HOME;
const out = {};

function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

async function main() {
  const srv = http.createServer((req, res) => {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ ok: true, ttl: 75 }));
  });
  await new Promise((r) => srv.listen(0, '127.0.0.1', r));
  const serverBase = 'http://127.0.0.1:' + srv.address().port;

  fs.mkdirSync(path.join(HOME, '.echo-desktop'), { recursive: true });
  fs.writeFileSync(path.join(HOME, '.echo-desktop', 'config.json'), JSON.stringify({
    serverBase,
    secret: 'test-secret',
    heartbeatMs: 400,
    chromePath: process.env.FAKE_CHROME,
    cloudflaredPath: process.env.FAKE_CF
  }));

  const { Bridge } = require(process.env.BRIDGE_JS);
  const bridge = new Bridge();
  const log = [];
  bridge.on('log', (l) => log.push(l));

  await bridge.start().catch(() => {});
  await sleep(800);
  out.backoffMs = bridge._tunnelBackoffMs;
  out.bridgeError = bridge.lastError;
  out.retryLines = log.filter((l) => /Retrying the tunnel/.test(l));

  await bridge.stop();
  srv.close();
  console.log('RESULT ' + JSON.stringify(out));
  process.exit(0);
}

main().catch((e) => {
  console.log('RESULT ' + JSON.stringify({ harnessError: String(e && e.stack || e) }));
  process.exit(1);
});
"""

FAKE_CF_429 = r"""#!/bin/bash
echo "failed to request quick Tunnel: quick tunnel provisioning failed with status 429" >&2
exit 1
"""


@pytest.fixture(scope="module")
def run_bridge_429(tmp_path_factory) -> dict:
    tmp = tmp_path_factory.mktemp("bridge429")
    home = tmp / "home"
    home.mkdir()
    chrome = tmp / "fake-chrome"
    chrome.write_text(FAKE_CHROME)
    chrome.chmod(0o755)
    cf = tmp / "fake-cloudflared-429"
    cf.write_text(FAKE_CF_429)
    cf.chmod(0o755)
    harness = tmp / "harness429.js"
    harness.write_text(HARNESS_429)

    env = dict(os.environ)
    env.update(
        # These pin the quick-tunnel path (the 0.9.0 default is the relay).
        NEO_CDP_TRANSPORT="tunnel",
        HOME=str(home),
        FAKE_CHROME=str(chrome),
        FAKE_CF=str(cf),
        BRIDGE_JS=str(BRIDGE_JS),
    )
    proc = subprocess.run(
        ["node", str(harness)], env=env, capture_output=True, text=True, timeout=120
    )
    line = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT ")]
    assert line, f"harness produced no result\nstdout={proc.stdout[-2000:]}\nstderr={proc.stderr[-2000:]}"
    data = json.loads(line[-1][len("RESULT "):])
    assert "harnessError" not in data, data.get("harnessError")
    return data


def test_h_a_rate_limited_tunnel_backs_off_for_real(run_bridge_429):
    """429 means our own retries are the problem; 2-minute polling keeps the
    per-IP throttle hot forever. The backoff must reach the 15-60 min band."""
    data = run_bridge_429
    assert "status 429" in (data["bridgeError"] or ""), data["bridgeError"]
    assert data["backoffMs"] >= 15 * 60000, (
        f"a 429 must push the retry out at least 15 minutes, got {data['backoffMs']}ms"
    )
    assert data["backoffMs"] <= 60 * 60000, "cap the rate-limited backoff at an hour"
    assert data["retryLines"], "the slow retry must still be scheduled and logged"
