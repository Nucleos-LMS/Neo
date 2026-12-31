"""A dead cloudflared must arrive with its last words, and its exit status.

Real failure (Alex's MacBook Air). Three fixes deep — the tail
rides the heartbeat, the server stopped clipping it to its greeting — his
device row STILL read:

    cloudflared exited before a tunnel URL appeared
      INF Thank you for trying Cloudflare Tunnel...
      INF Requesting new quick Tunnel on trycloudflare.com...

and not one word about why. The report named no exit status, and 'exited'
is the one description of a death that cannot be acted on: 'exited with
code 1' (it refused), 'killed by SIGKILL' (something else killed it) and
'exited with code 0' (it believed it was finished) are three different
problems with three different fixes. That is what these pin down.

A second, latent hazard is fixed alongside and guarded here: the failure
used to settle on the child's 'exit' event, but a process ending and its
stdio draining are separate events, so a last stderr line could still be
unread in the pipe when the message was built — and the line that explains
a failure is precisely the last one. 'close' fires only once stdout and
stderr are closed. (Honest note: a stand-in cloudflared delivers its output
before 'exit' every time, so the test below passes either way; 'close' is
correct by Node's contract rather than by reproduction.)

These drive the REAL desktop/bridge.js under node against a stand-in
cloudflared, because none of it is visible to a test that reads source.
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

PROBE = r"""
const { Bridge } = require(process.env.BRIDGE_JS);
const b = new Bridge();
b.gatePort = 9222;  // the CDP gate the tunnel fronts (normally opened by _spawnChrome)
b.running = true;                     // so _ensureTunnel composes lastError
b._ensureTunnel({ cloudflaredPath: process.env.FAKE_CF, gatePort: 9222 })
  .then(() => {
    done({ lastError: b.lastError, resolved: true, url: b.tunnelUrl });
  })
  .catch((e) => {
    done({ lastError: b.lastError, error: String(e) });
  });

function done(payload) {
  b.running = false;
  b._clearTunnelRetry();
  // a tunnel that came up is still running: let go of it, or node waits.
  try { if (b.tunnelProc) b.tunnelProc.kill('SIGKILL'); } catch (_e) {}
  console.log(JSON.stringify(payload));
  process.exit(0);
}
"""


def _fake_cloudflared(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "cloudflared"
    p.write_text("#!/bin/sh\n" + textwrap.dedent(body))
    p.chmod(p.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return p


def _run(tmp_path: Path, body: str) -> dict:
    fake = _fake_cloudflared(tmp_path, body)
    env = {**os.environ, "BRIDGE_JS": str(BRIDGE_JS), "FAKE_CF": str(fake)}
    res = subprocess.run(
        ["node", "-e", PROBE], capture_output=True, text=True, timeout=60, env=env
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip().splitlines()[-1])


def test_the_last_line_before_it_dies_survives(tmp_path: Path) -> None:
    """The reason is always the FINAL line. Guards the 'close' path: this
    must keep holding however fast cloudflared dies after writing it."""
    out = _run(
        tmp_path,
        """
        echo "INF Thank you for trying Cloudflare Tunnel." >&2
        echo "INF Requesting new quick Tunnel on trycloudflare.com..." >&2
        echo "ERR failed to request quick Tunnel: dial tcp: i/o timeout" >&2
        exit 1
        """,
    )
    assert "failed to request quick Tunnel" in out["lastError"]
    assert "i/o timeout" in out["lastError"]


def test_the_exit_code_is_named(tmp_path: Path) -> None:
    out = _run(tmp_path, 'echo "INF Requesting new quick Tunnel..." >&2\nexit 1\n')
    assert "exited with code 1" in out["lastError"]


def test_a_killed_cloudflared_says_so(tmp_path: Path) -> None:
    """Silent death is the case with no tail at all — the signal IS the
    diagnosis, and 'exited' would hide it."""
    out = _run(tmp_path, 'kill -9 $$\nsleep 5\n')
    assert "killed by SIGKILL" in out["lastError"], out


def test_a_clean_exit_with_no_url_is_still_a_failure(tmp_path: Path) -> None:
    """code 0 and no URL is not success — it used to read identically to a
    crash, so the two got diagnosed the same way."""
    out = _run(tmp_path, 'echo "INF Requesting new quick Tunnel..." >&2\nexit 0\n')
    assert "exited with code 0" in out["lastError"]
    assert "before a tunnel URL appeared" in out["lastError"]


def test_a_working_tunnel_still_resolves(tmp_path: Path) -> None:
    """The fix must not break the path that works: a URL on stderr wins
    even though the process then keeps running."""
    out = _run(
        tmp_path,
        """
        echo "INF Requesting new quick Tunnel on trycloudflare.com..." >&2
        echo "INF |  https://example-parrot-mint.trycloudflare.com  |" >&2
        sleep 20
        """,
    )
    assert out.get("resolved") is True
    assert out["lastError"] is None


def test_exit_reason_wording() -> None:
    res = subprocess.run(
        [
            "node",
            "-e",
            "const b=require(process.env.BRIDGE_JS);"
            "console.log(JSON.stringify([b.exitReason(1,null),"
            "b.exitReason(null,'SIGTERM'),b.exitReason(null,null)]))",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "BRIDGE_JS": str(BRIDGE_JS)},
    )
    assert res.returncode == 0, res.stderr
    code, signal, unknown = json.loads(res.stdout)
    assert code == "cloudflared exited with code 1 before a tunnel URL appeared"
    assert signal == "cloudflared killed by SIGTERM before a tunnel URL appeared"
    assert unknown == "cloudflared exited before a tunnel URL appeared"
