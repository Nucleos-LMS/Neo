"""Desktop 0.9.3: a clean sign-in window with no automation attached.

WHY. Google refuses to sign in to a browser under automation ("This browser
or app may not be secure"), and the bridge Chrome ALWAYS runs with
--remote-debugging-pipe. Cookies live in the profile, not the process, so the
fix is to close the piped Chrome, open the SAME profile as an ordinary window
for the person to sign in, and bring the bridge back once they quit it. The
session survives the relaunch with the pipe.

The desktop half runs the REAL desktop/bridge.js under node with a fake
Chrome (a shell script that records its argv and waits to be killed), with
_bringUp stubbed so no real browser starts, and `pkill` a recorder on PATH.
The server half drives the command route and the beat.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
os.environ.setdefault("VULCAN_ENV", "dev")

BRIDGE_JS = REPO / "desktop" / "bridge.js"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(
    NODE is None or not BRIDGE_JS.exists(),
    reason="node (or desktop/bridge.js) not available",
)

from neo.web.tests.test_device_identity import (  # noqa: E402,F401
    ALEX, HARP, _login, app, client, env,
)
from neo.web.tests.test_device_update_prompt import (  # noqa: E402
    _beat, _pair, published,  # noqa: F401
)

PKILL = r"""#!/bin/sh
printf '%s\n' "$*" >> "$PKILL_LOG"
exit 0
"""

# Records its argv, then waits. SIGTERM is a clean quit (what Chrome does on
# SIGTERM: flush cookies, exit 0). FAKE_MODE=exit quits at once.
FAKE_CHROME = r"""#!/bin/sh
for a in "$@"; do printf '%s\n' "$a"; done > "$ARGV_LOG"
if [ "$FAKE_MODE" = "exit" ]; then exit 0; fi
trap 'echo TERM >> "$SIG_LOG"; exit 0' TERM
while :; do sleep 0.05; done
"""

HARNESS = r"""
const fs = require('fs');
const path = require('path');
const { Bridge } = require(process.env.BRIDGE_JS);
const config = require(path.join(path.dirname(process.env.BRIDGE_JS), 'config.js'));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const until = async (fn, ms) => { const d = Date.now() + (ms || 5000); while (!fn() && Date.now() < d) await sleep(20); return fn(); };
config.save({ secret: 'test-secret', chromePath: process.env.FAKE_CHROME });

const scenario = process.env.SCENARIO;
const out = { profileDir: config.CHROME_PROFILE_DIR, log: [] };
const b = new Bridge();
b._log = (m) => out.log.push(String(m));
b._emitStatus = () => {};
b._heartbeatOnce = async () => {};
b._startActivityWatch = () => {};
b._stopActivityWatch = () => {};
b._cleanSettleMs = 200;
let ups = 0;
b._bringUp = async () => { ups += 1; };
const argv = () => { try { return fs.readFileSync(process.env.ARGV_LOG, 'utf8').split('\n').filter(Boolean); } catch (_e) { return null; } };
const sigs = () => { try { return fs.readFileSync(process.env.SIG_LOG, 'utf8').split('\n').filter(Boolean); } catch (_e) { return []; } };

(async () => {
  await b.start();                       // the bridge is on (stubbed bring-up)
  out.upsBefore = ups;
  if (scenario === 'person-quits') {
    out.r = await b.handleCommand({ id: 'c1', cmd: 'clean_signin',
      args: { url: 'https://accounts.google.com/ServiceLogin?continue=https://photos.google.com/' } });
    out.argv = argv();
    out.during = { running: b.running, view: b.status().cleanSignin, ups };
    await b.start();                     // a tray Start mid-session is a no-op
    out.upsAfterStartDuring = ups;
    // The person quits that Chrome.
    const pid = b._cleanSignin && b._cleanSignin.proc && b._cleanSignin.proc.pid;
    process.kill(pid, 'SIGTERM');
    await until(() => !b._cleanSignin && ups > out.upsBefore);
    await sleep(50);
    out.after = { running: b.running, view: b.status().cleanSignin, ups, last: b.lastCommand };
  } else if (scenario === 'end-command') {
    out.r = await b.handleCommand({ id: 'c1', cmd: 'clean_signin', args: { url: 'https://accounts.google.com/' } });
    out.end = await b.handleCommand({ id: 'c2', cmd: 'end_clean_signin' });
    out.sigs = sigs();
    out.after = { running: b.running, open: !!b._cleanSignin, ups };
    out.endAgain = await b.handleCommand({ id: 'c3', cmd: 'end_clean_signin' });
  } else if (scenario === 'timeout') {
    b._cleanMinuteMs = 150;
    out.r = await b.handleCommand({ id: 'c1', cmd: 'clean_signin', args: { url: 'https://accounts.google.com/', timeout_mins: 1 } });
    await until(() => !b._cleanSignin && ups > out.upsBefore);
    await sleep(50);
    out.sigs = sigs();
    out.after = { running: b.running, ups, last: b.lastCommand };
  } else if (scenario === 'bad-url') {
    out.r1 = await b.handleCommand({ id: 'c1', cmd: 'clean_signin', args: { url: 'javascript:alert(1)' } });
    out.r2 = await b.handleCommand({ id: 'c2', cmd: 'clean_signin', args: { url: 'https://u:p@accounts.google.com/' } });
    out.r3 = await b.handleCommand({ id: 'c3', cmd: 'clean_signin', args: {} });
    out.argv = argv();
    out.after = { running: b.running, ups };
  } else if (scenario === 'early-exit') {
    out.r = await b.handleCommand({ id: 'c1', cmd: 'clean_signin', args: { url: 'https://accounts.google.com/' } });
    out.after = { running: b.running, open: !!b._cleanSignin, ups };
  } else if (scenario === 'stop-during') {
    out.r = await b.handleCommand({ id: 'c1', cmd: 'clean_signin', args: { url: 'https://accounts.google.com/' } });
    await b.stop();                      // app quit / update relaunch
    await until(() => !b._cleanSignin);
    await sleep(50);
    out.sigs = sigs();
    out.after = { running: b.running, open: !!b._cleanSignin, ups };
  } else if (scenario === 'restart-supersedes') {
    out.r = await b.handleCommand({ id: 'c1', cmd: 'clean_signin', args: { url: 'https://accounts.google.com/' } });
    out.dup = await b.handleCommand({ id: 'c9', cmd: 'clean_signin', args: { url: 'https://accounts.google.com/' } });
    out.restart = await b.handleCommand({ id: 'c2', cmd: 'restart_browser' });
    out.sigs = sigs();
    out.after = { running: b.running, open: !!b._cleanSignin, ups };
  }
  b.running = false;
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
    chrome = fakebin / "fake-chrome"
    chrome.write_text(FAKE_CHROME)
    chrome.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "HOME": str(home),
        "PATH": f"{fakebin}:{Path(NODE).parent}:/usr/bin:/bin",
        "BRIDGE_JS": str(BRIDGE_JS),
        "FAKE_CHROME": str(chrome),
        "ARGV_LOG": str(tmp_path / "argv.log"),
        "SIG_LOG": str(tmp_path / "sig.log"),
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


# ---- desktop half ----------------------------------------------------------

@needs_node
def test_the_window_is_the_same_profile_with_no_automation(tmp_path):
    out = _run(tmp_path, "person-quits")
    assert out["r"]["ok"] is True, out["log"]
    argv = out["argv"]
    assert f"--user-data-dir={out['profileDir']}" in argv
    assert argv[-1].startswith("https://accounts.google.com/ServiceLogin")
    # The whole point: nothing that marks the browser as automated.
    for flag in argv:
        assert not flag.startswith("--remote-debugging"), argv
        assert flag not in ("--enable-automation", "--no-startup-window",
                            "--disable-renderer-backgrounding",
                            "--disable-background-timer-throttling",
                            "--disable-backgrounding-occluded-windows"), argv
    # The piped Chrome was killed first, matching ONLY the Neo profile dir.
    assert out["pkills"] and all(p == f"-9 -f {out['profileDir']}" for p in out["pkills"])


@needs_node
def test_the_bridge_pauses_then_comes_back_when_the_person_quits(tmp_path):
    out = _run(tmp_path, "person-quits")
    d = out["during"]
    assert d["running"] is False, "every relaunch path bails on !running"
    assert d["view"]["active"] is True and d["view"]["host"] == "accounts.google.com"
    assert 0 < d["view"]["endsInSecs"] <= 20 * 60
    assert out["upsAfterStartDuring"] == out["upsBefore"], "Start mid-session must not launch the piped Chrome"
    a = out["after"]
    assert a["running"] is True and a["view"] is None
    assert a["ups"] == out["upsBefore"] + 1
    assert a["last"]["cmd"] == "end_clean_signin" and a["last"]["ok"] is True
    assert a["last"]["id"] == "c1:end" and "person" in a["last"]["reason"]


@needs_node
def test_end_clean_signin_closes_the_window_gracefully(tmp_path):
    out = _run(tmp_path, "end-command")
    assert out["r"]["ok"] is True and out["end"]["ok"] is True, out["log"]
    assert out["sigs"] == ["TERM"], "SIGTERM, so Chrome flushes the cookie store"
    assert out["after"] == {"running": True, "open": False, "ups": out["upsBefore"] + 1}
    assert out["endAgain"]["ok"] is False and "no clean sign-in" in out["endAgain"]["error"]


@needs_node
def test_the_window_times_out_and_the_bridge_returns(tmp_path):
    out = _run(tmp_path, "timeout")
    assert out["sigs"] == ["TERM"]
    assert out["after"]["running"] is True and out["after"]["ups"] == out["upsBefore"] + 1
    assert "timed out" in out["after"]["last"]["reason"]


@needs_node
def test_bad_urls_are_refused_before_anything_is_touched(tmp_path):
    out = _run(tmp_path, "bad-url")
    for k in ("r1", "r2", "r3"):
        assert out[k]["ok"] is False, out[k]
    assert "http(s)" in out["r1"]["error"]
    assert "credentials" in out["r2"]["error"]
    assert "needs a url" in out["r3"]["error"]
    assert out["argv"] is None and out["pkills"] == []
    assert out["after"] == {"running": True, "ups": out["upsBefore"]}


@needs_node
def test_a_window_that_closes_at_once_fails_and_restores_the_bridge(tmp_path):
    out = _run(tmp_path, "early-exit", FAKE_MODE="exit")
    assert out["r"]["ok"] is False and "exited at once" in out["r"]["error"]
    assert out["after"] == {"running": True, "open": False, "ups": out["upsBefore"] + 1}


@needs_node
def test_quitting_the_app_closes_the_window_and_does_not_restart(tmp_path):
    """The update relaunch path calls stop(): it must never wait on, or be
    undone by, an open sign-in window (remote update is a release blocker)."""
    out = _run(tmp_path, "stop-during")
    assert out["sigs"] == ["TERM"]
    assert out["after"] == {"running": False, "open": False, "ups": out["upsBefore"]}


@needs_node
def test_a_recovery_command_supersedes_the_window(tmp_path):
    out = _run(tmp_path, "restart-supersedes")
    assert out["dup"]["ok"] is False and "already open" in out["dup"]["error"]
    assert out["restart"]["ok"] is True
    assert out["sigs"] == ["TERM"]
    assert out["after"]["running"] is True and out["after"]["open"] is False
    assert out["after"]["ups"] == out["upsBefore"] + 1, "one bring-up, not two"


# ---- server half -----------------------------------------------------------

def _cmd(client, label="Air", **body):
    return client.post(f"/api/desktop/devices/{label}/command", json=body)


def test_clean_signin_rides_the_beat_with_clean_args(client, app, env, published):
    _login(client, app, ALEX, role="super_admin")
    tok = _pair(client)
    _beat(client, tok, version="0.9.3")
    r = _cmd(client, cmd="clean_signin",
             args={"url": "https://accounts.google.com/", "timeout_mins": 500, "rm": "/"})
    assert r.status_code == 200, r.text
    got = _beat(client, tok, version="0.9.3")["command"]
    assert got["cmd"] == "clean_signin"
    assert got["args"] == {"url": "https://accounts.google.com/", "timeout_mins": 60}


@pytest.mark.parametrize("args", [
    {}, {"url": "javascript:alert(1)"}, {"url": "file:///etc/passwd"},
    {"url": "https://u:p@accounts.google.com/"}, {"url": "https://x/" + "a" * 3000},
    {"url": "https://accounts.google.com/", "timeout_mins": "soon"},
])
def test_bad_clean_signin_args_are_refused(client, app, env, published, args):
    _login(client, app, ALEX, role="super_admin")
    tok = _pair(client)
    _beat(client, tok, version="0.9.3")
    r = _cmd(client, cmd="clean_signin", args=args)
    assert r.status_code == 400 and r.json()["error"] == "bad_args", r.text
    assert "command" not in _beat(client, tok, version="0.9.3")


def test_a_092_app_is_told_to_update_for_clean_signin(client, app, env, published):
    _login(client, app, ALEX, role="super_admin")
    tok = _pair(client)
    _beat(client, tok, version="0.9.2")
    r = _cmd(client, cmd="clean_signin", args={"url": "https://accounts.google.com/"})
    assert r.status_code == 409
    assert r.json()["error"] == "app_too_old" and r.json()["min_version"] == "0.9.3"
    # ... while the 0.8.8 commands still work on it.
    assert _cmd(client, cmd="restart_browser").status_code == 200


def test_i_cannot_open_a_window_on_someone_elses_mac(client, app, env, published):
    _login(client, app, ALEX, role="super_admin")
    tok = _pair(client)
    _beat(client, tok, version="0.9.3")
    _login(client, app, HARP)
    r = _cmd(client, cmd="clean_signin", args={"url": "https://accounts.google.com/"})
    assert r.status_code == 404
    _login(client, app, ALEX, role="super_admin")
    assert "command" not in _beat(client, tok, version="0.9.3")


def test_the_open_window_and_its_end_reach_the_web_app(client, app, env, published):
    _login(client, app, ALEX, role="super_admin")
    tok = _pair(client)
    _beat(client, tok, version="0.9.3")
    _beat(client, tok, version="0.9.3",
          bridge={"running": False, "cleanSignin": {
              "active": True, "host": "accounts.google.com",
              "since": 1765600000000, "endsInSecs": 1100, "junk": "x"}})
    dev = client.get("/api/desktop/status").json()["devices"][0]
    assert dev["clean_signin_supported"] is True
    cs = dev["bridge_clean_signin"]
    assert cs == {"active": True, "host": "accounts.google.com",
                  "since": 1765600000.0, "ends_in_secs": 1100}
    _beat(client, tok, version="0.9.3", bridge={"running": True},
          command={"id": "abc:end", "cmd": "end_clean_signin", "ok": True,
                   "error": None, "at": 1765600100000, "reason": "closed by the person"})
    dev = client.get("/api/desktop/status").json()["devices"][0]
    assert dev["bridge_clean_signin"] is None
    assert dev["command_result"]["cmd"] == "end_clean_signin"
    assert dev["command_result"]["reason"] == "closed by the person"


def test_neo_device_cli_sends_clean_signin(monkeypatch):
    from tools import neo_device
    sent = []
    monkeypatch.setattr(neo_device, "call",
                        lambda m, p, b=None: (sent.append((m, p, b)) or (200, {"ok": True})))
    assert neo_device.main(["clean-signin", "Kim's Mac mini", "--url",
                            "https://accounts.google.com/", "--minutes", "15"]) == 0
    assert neo_device.main(["end-clean-signin", "Kim's Mac mini"]) == 0
    assert sent[0] == ("POST", "/api/desktop/devices/Kim%27s%20Mac%20mini/command",
                       {"cmd": "clean_signin",
                        "args": {"url": "https://accounts.google.com/", "timeout_mins": 15}})
    assert sent[1][2] == {"cmd": "end_clean_signin"}
