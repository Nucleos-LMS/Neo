"""A tunnel that dies right after coming up must back off, not crash-loop.

Real failure (Alex's Windows VM). The per-IP quick-tunnel 429
finally cleared, cloudflared minted two real URLs — and exited with code 1
seconds after each one. The URL is minted over an HTTPS API call, so it
proves nothing about the data-plane connection to Cloudflare's edge; on
this VM's NAT the QUIC/UDP transport never worked. The bridge's recovery
path retried INSTANTLY on every post-URL death, each retry was itself a new
quick-tunnel creation, and within minutes the rate limit that had just
cleared was tripped again. The device then sat in hour-long 429 backoffs
describing a different problem than the one it had.

Three behaviours pinned here, driving the REAL desktop/bridge.js under node
against a stand-in cloudflared (same harness as
test_bridge_tunnel_exit_reason.py):

  1. A short-lived tunnel death is NOT retried instantly: the retry ladder
     schedules it, the second short death waits a rate-limit-sized window,
     and the dying words land in lastError so the heartbeat can explain it.
  2. The retry after a short-lived death adds --protocol http2 — TCP gets
     through networks that eat UDP.
  3. A LONG-lived tunnel death (wifi blip, laptop nap) still recovers
     instantly — the backoff is for tunnels that never really worked — and
     a deliberate stale-kill's own 'close' event must not clobber the
     replacement tunnel's state.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
BRIDGE_JS = REPO / "desktop" / "bridge.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None or not BRIDGE_JS.exists(),
    reason="node (or desktop/bridge.js) not available",
)


def _fake_cloudflared(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "cloudflared"
    p.write_text("#!/bin/sh\n" + textwrap.dedent(body))
    p.chmod(p.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return p


def _env(tmp_path: Path, fake: Path) -> dict:
    # The retry/recover paths re-read config.load(), which resolves
    # ~/.echo-desktop/config.json — point HOME at the sandbox so those
    # paths find the same stand-in cloudflared the first launch used.
    home = tmp_path / "home"
    (home / ".echo-desktop").mkdir(parents=True, exist_ok=True)
    (home / ".echo-desktop" / "config.json").write_text(
        json.dumps({"cloudflaredPath": str(fake), "gatePort": 9222})
    )
    return {
        **os.environ,
        "BRIDGE_JS": str(BRIDGE_JS),
        "FAKE_CF": str(fake),
        "SPAWN_LOG": str(tmp_path / "spawns.log"),
        "HOME": str(home),
        # Quick-tunnel path (the 0.9.0 default is the relay).
        "NEO_CDP_TRANSPORT": "tunnel",
    }


def _run_probe(tmp_path: Path, fake_body: str, probe: str, timeout: int = 60) -> dict:
    fake = _fake_cloudflared(tmp_path, fake_body)
    env = _env(tmp_path, fake)
    res = subprocess.run(
        ["node", "-e", probe], capture_output=True, text=True, timeout=timeout, env=env
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip().splitlines()[-1])


DIES_YOUNG = """
    echo "$@" >> "$SPAWN_LOG"
    echo "INF Requesting new quick Tunnel on trycloudflare.com..." >&2
    echo "INF |  https://example-crashloop.trycloudflare.com  |" >&2
    sleep 0.5
    echo "ERR failed to dial to the edge: quic: handshake timeout" >&2
    exit 1
"""

STAYS_UP = """
    echo "$@" >> "$SPAWN_LOG"
    echo "INF Requesting new quick Tunnel on trycloudflare.com..." >&2
    echo "INF |  https://fake-longlived-$$.trycloudflare.com  |" >&2
    sleep 30
"""

CRASHLOOP_PROBE = r"""
const fs = require('fs');
const { Bridge } = require(process.env.BRIDGE_JS);
const b = new Bridge();
b.gatePort = 9222;  // the CDP gate the tunnel fronts (normally opened by _spawnChrome)
b.running = true;
const spawnArgs = () => {
  try {
    return fs.readFileSync(process.env.SPAWN_LOG, 'utf8').trim().split('\n').filter(Boolean);
  } catch (_e) { return []; }
};
const findings = {};
b._ensureTunnel({ cloudflaredPath: process.env.FAKE_CF, gatePort: 9222 }).catch(() => {});
// Death #1 lands around t=0.7s; the first scheduled retry cannot fire
// before t=5s. Sampling at 2.5s therefore sees the gap an instant-recovery
// bug would have already filled with a second spawn.
setTimeout(() => {
  findings.afterFirstDeath = {
    spawns: spawnArgs().length,
    forceHttp2: b._forceHttp2,
    lastError: b.lastError,
    backoffMs: b._tunnelBackoffMs,
    hasProc: !!b.tunnelProc,
    retryPending: !!b._tunnelRetryTimer,
  };
}, 2500);
const poll = setInterval(() => {
  if (b._shortTunnelDeaths >= 2) {
    clearInterval(poll);
    findings.afterSecondDeath = {
      spawns: spawnArgs(),
      backoffMs: b._tunnelBackoffMs,
      retryPending: !!b._tunnelRetryTimer,
    };
    done();
  }
}, 200);
setTimeout(() => { clearInterval(poll); findings.timedOut = true; done(); }, 30000);
function done() {
  b.running = false;
  b._clearTunnelRetry();
  try { if (b.tunnelProc) b.tunnelProc.kill('SIGKILL'); } catch (_e) {}
  console.log(JSON.stringify(findings));
  process.exit(0);
}
"""


def test_short_lived_death_backs_off_and_switches_to_http2(tmp_path: Path) -> None:
    out = _run_probe(tmp_path, DIES_YOUNG, CRASHLOOP_PROBE)
    assert not out.get("timedOut"), out
    first = out["afterFirstDeath"]
    # No instant recreation: one spawn so far, a retry scheduled, no proc.
    assert first["spawns"] == 1, first
    assert first["hasProc"] is False
    assert first["retryPending"] is True
    # The switch to http2 happened, and the dying words survived.
    assert first["forceHttp2"] is True
    assert "died" in (first["lastError"] or "")
    assert "quic: handshake timeout" in (first["lastError"] or "")
    second = out["afterSecondDeath"]
    # The retry carried --protocol http2.
    assert len(second["spawns"]) == 2, second
    assert "--protocol http2" in second["spawns"][1]
    assert "--protocol" not in second["spawns"][0]
    # Two short deaths in a row = every creation is burning the per-IP
    # limit: the next wait must be rate-limit-sized, not the 5s ladder.
    assert second["backoffMs"] >= 15 * 60000, second
    assert second["retryPending"] is True


LONGLIVED_PROBE = r"""
const fs = require('fs');
const { Bridge } = require(process.env.BRIDGE_JS);
const b = new Bridge();
b.gatePort = 9222;  // the CDP gate the tunnel fronts (normally opened by _spawnChrome)
b.running = true;
const spawnArgs = () => {
  try {
    return fs.readFileSync(process.env.SPAWN_LOG, 'utf8').trim().split('\n').filter(Boolean);
  } catch (_e) { return []; }
};
const findings = {};
b._ensureTunnel({ cloudflaredPath: process.env.FAKE_CF, gatePort: 9222 })
  .then(() => {
    // Backdate the tunnel's birth: this death is "an hour in", not "young".
    b._tunnelUpAt = Date.now() - 600000;
    b._recoverTunnel('tunnel-stale'); // deliberate kill + instant replace
    setTimeout(() => {
      findings.spawns = spawnArgs().length;
      findings.forceHttp2 = b._forceHttp2;
      findings.shortDeaths = b._shortTunnelDeaths;
      // The replacement tunnel's URL must survive the OLD process's own
      // 'close' event (the __echoReplaced guard).
      findings.url = b.tunnelUrl;
      done();
    }, 2500);
  })
  .catch((e) => { findings.error = String(e); done(); });
setTimeout(() => { findings.timedOut = true; done(); }, 30000);
let finished = false;
function done() {
  if (finished) return; finished = true;
  b.running = false;
  b._clearTunnelRetry();
  try { if (b.tunnelProc) b.tunnelProc.kill('SIGKILL'); } catch (_e) {}
  console.log(JSON.stringify(findings));
  process.exit(0);
}
"""


def test_long_lived_death_still_recovers_instantly(tmp_path: Path) -> None:
    out = _run_probe(tmp_path, STAYS_UP, LONGLIVED_PROBE)
    assert not out.get("timedOut") and not out.get("error"), out
    # Instant replacement: two spawns inside 2.5s, no protocol switch, and
    # the new tunnel's URL still standing (old proc's close didn't null it).
    assert out["spawns"] == 2, out
    assert out["forceHttp2"] is False
    assert out["shortDeaths"] == 0
    assert out["url"] and "trycloudflare.com" in out["url"]


URL_AFTER_2S = """
    echo "$@" >> "$SPAWN_LOG"
    echo "INF Requesting new quick Tunnel on trycloudflare.com..." >&2
    sleep 2
    echo "INF |  https://fake-backstop-$$.trycloudflare.com  |" >&2
    sleep 30
"""

BACKSTOP_PROBE = r"""
const fs = require('fs');
const { Bridge } = require(process.env.BRIDGE_JS);
const b = new Bridge();
b.gatePort = 9222;  // the CDP gate the tunnel fronts (normally opened by _spawnChrome)
b.running = true;
const cfg = {
  secret: 'test-secret',
  serverBase: 'http://127.0.0.1:1',   // nothing listens; beat catch eats it
  cloudflaredPath: process.env.FAKE_CF,
  gatePort: 9222,
};
const spawnCount = () => {
  try {
    return fs.readFileSync(process.env.SPAWN_LOG, 'utf8').trim().split('\n').filter(Boolean).length;
  } catch (_e) { return 0; }
};
// The count comes from the stand-in cloudflared's OWN first line, so a
// spawn shows up only once that child shell has run — which on a loaded CI
// runner can trail the beat by well over a tick (CI once sampled 0
// with _tunnelLaunching already true). Poll for the expected count instead
// of sampling once; a 'none / no more' check waits out the same window so
// a stray spawn has time to show up rather than passing by being slow.
const settle = async (want, ms) => {
  const until = Date.now() + ms;
  while (Date.now() < until && spawnCount() < want) {
    await new Promise((r) => setTimeout(r, 25));
  }
  return spawnCount();
};
const findings = {};
(async () => {
  // Phase 1: a retry IS pending — the backstop must respect the window.
  b._tunnelRetryTimer = setTimeout(() => {}, 600000);
  b._tunnelRetryAt = Date.now() + 600000;
  await b._beatInner(cfg).catch(() => {});
  findings.spawnsWithRetryPending = await settle(1, 750);
  clearTimeout(b._tunnelRetryTimer);
  b._tunnelRetryTimer = null;
  b._tunnelRetryAt = 0;
  // Phase 2: the stuck state — running, no tunnel, NOTHING pending. This is
  // exactly what Alex's VM beat looked like for an hour on 2026-10-02.
  await b._beatInner(cfg).catch(() => {});
  findings.launchingAfterKick = b._tunnelLaunching;
  findings.spawnsAfterStuckBeat = await settle(1, 5000);
  // Phase 3: a second beat mid-launch must NOT stack another cloudflared.
  await b._beatInner(cfg).catch(() => {});
  findings.spawnsAfterSecondBeat = await settle(2, 750);
  // The kicked launch settles (URL prints at t=2s).
  await new Promise((r) => setTimeout(r, 3500));
  findings.url = b.tunnelUrl;
  findings.spawnsAtEnd = spawnCount();
  done();
})().catch((e) => { findings.error = String(e); done(); });
setTimeout(() => { findings.timedOut = true; done(); }, 30000);
let finished = false;
function done() {
  if (finished) return; finished = true;
  b.running = false;
  b._clearTunnelRetry();
  try { if (b.tunnelProc) b.tunnelProc.kill('SIGKILL'); } catch (_e) {}
  console.log(JSON.stringify(findings));
  process.exit(0);
}
"""


def test_heartbeat_backstop_relaunches_a_stuck_tunnel(tmp_path: Path) -> None:
    """Running + no tunnel + nothing pending => the beat starts a launch.

    A scheduled retry evaporated across a VM suspend/resume (Alex's Windows
    VM): the bridge sat 'running' with no tunnel, no retry and
    no error updates for over an hour. The 30s heartbeat demonstrably kept
    firing through the whole window, so it now owns the invariant — while
    still honoring a pending backoff window and never stacking launches.
    """
    out = _run_probe(tmp_path, URL_AFTER_2S, BACKSTOP_PROBE)
    assert not out.get("timedOut") and not out.get("error"), out
    # A pending retry window is honored — no early spawn.
    assert out["spawnsWithRetryPending"] == 0, out
    # The stuck state gets kicked exactly once, even across a second beat.
    assert out["spawnsAfterStuckBeat"] == 1, out
    assert out["launchingAfterKick"] is True, out
    assert out["spawnsAfterSecondBeat"] == 1, out
    assert out["spawnsAtEnd"] == 1, out
    # And the kicked launch actually came up.
    assert (out["url"] or "").startswith("https://fake-backstop"), out
