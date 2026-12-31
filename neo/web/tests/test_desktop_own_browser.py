"""Desktop 0.9.4: on macOS the bridge runs its OWN browser.

WHY. Up to 0.9.3 the bridge launched /Applications/Google Chrome.app with
--remote-debugging-pipe on its own profile, at login, windowless. macOS
LaunchServices tracks apps by bundle id (com.google.Chrome), not by profile,
so a Dock click, Cmd-Tab or a link opened from Mail landed in that RUNNING
automation-attached instance. Google refuses sign-in there, and the person's
own Chrome never started. The bridge must not take over the user's browser.

THE FIX. Chrome for Testing (bundle id com.google.chrome.for.testing) is a
different app. The bridge installs it under ~/.neo-desktop/browser and runs
that. Its cookie key lives under "Chromium Safe Storage", not "Chrome Safe
Storage", so the profile's cookies are carried across ONCE over CDP (Google
Chrome exports them decrypted, CfT imports them) instead of being lost.

These run the REAL desktop/bridge.js under node with process.platform faked
to darwin, a fake pipe Chrome for both browsers, and the CfT download/extract
injected.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
BRIDGE_JS = REPO / "desktop" / "bridge.js"
OWN_JS = REPO / "desktop" / "own_browser.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(
    NODE is None or not BRIDGE_JS.exists(),
    reason="node (or desktop/bridge.js) not available",
)

PKILL = r"""#!/bin/sh
printf '%s\n' "$*" >> "$PKILL_LOG"
exit 0
"""

# A pipe Chrome that records which binary ran with what argv, serves cookies
# from FAKE_COOKIES (Storage.getCookies), records Storage.setCookies, and quits
# on Browser.close (SIGKILL: a node process.exit can hang behind its blocked
# fd-3 read). FAKE_FAIL_EXPORT=1 makes getCookies fail.
FAKE = r"""#!/usr/bin/env node
'use strict';
const fs = require('fs');
fs.appendFileSync(process.env.RUN_LOG, JSON.stringify({ bin: process.argv[1], argv: process.argv.slice(2) }) + '\n');
let buf = '';
const out = fs.createWriteStream(null, { fd: 4 });
const reply = (id, result) => out.write(JSON.stringify({ id, result }) + '\0');
const error = (id, message) => out.write(JSON.stringify({ id, error: { code: -32000, message } }) + '\0');
const inp = fs.createReadStream(null, { fd: 3 });
inp.on('data', (d) => {
  buf += d.toString('utf8');
  let i;
  while ((i = buf.indexOf('\0')) >= 0) {
    const raw = buf.slice(0, i); buf = buf.slice(i + 1);
    let m; try { m = JSON.parse(raw); } catch (_e) { continue; }
    switch (m.method) {
      case 'Browser.getVersion':
        reply(m.id, { product: 'Chrome/stub', protocolVersion: '1.3', userAgent: 'stub', jsVersion: '0' }); break;
      case 'Target.getTargets': reply(m.id, { targetInfos: [] }); break;
      case 'Storage.getCookies':
        if (process.env.FAKE_FAIL_EXPORT === '1') { error(m.id, 'export refused'); break; }
        reply(m.id, { cookies: JSON.parse(fs.readFileSync(process.env.FAKE_COOKIES, 'utf8')) }); break;
      case 'Storage.setCookies': {
        const cs = (m.params && m.params.cookies) || [];
        if (cs.some((c) => c.name === 'bad') && cs.length > 1) { error(m.id, 'batch rejected'); break; }
        if (cs.some((c) => c.name === 'bad')) { error(m.id, 'bad cookie'); break; }
        for (const c of cs) fs.appendFileSync(process.env.SET_LOG, JSON.stringify(c) + '\n');
        reply(m.id, {}); break;
      }
      case 'Browser.close': reply(m.id, {}); setTimeout(() => process.kill(process.pid, 'SIGKILL'), 20); break;
      default: reply(m.id, {});
    }
  }
});
inp.on('end', () => process.exit(0));
inp.on('error', () => process.exit(0));
setInterval(() => {}, 1 << 30);
"""

HARNESS = r"""
Object.defineProperty(process, 'platform', { value: process.env.FAKE_PLATFORM || 'darwin' });
const fs = require('fs');
const path = require('path');
const { spawn } = require('child_process');
const { Bridge } = require(process.env.BRIDGE_JS);
const own = require(process.env.OWN_JS);
const config = require(path.join(path.dirname(process.env.BRIDGE_JS), 'config.js'));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const scenario = process.env.SCENARIO;
const profile = config.CHROME_PROFILE_DIR;
const out = { profileDir: profile, root: own.root(), log: [] };

const INDEX = { channels: { Stable: { version: '159.0.8154.59', downloads: { chrome: [
  { platform: 'mac-x64', url: 'https://cft-fixture.googleapis.com/159.0.8154.59/mac-x64/chrome-mac-x64.zip' },
  { platform: 'mac-arm64', url: 'https://cft-fixture.googleapis.com/159.0.8154.59/mac-arm64/chrome-mac-arm64.zip' } ] } } } };
let downloads = 0;
const deps = {
  arch: 'x64',
  fetchJson: async () => { if (process.env.INDEX_FAIL === '1') throw new Error('index unreachable'); return INDEX; },
  download: async (url, dest) => { downloads += 1; fs.writeFileSync(dest, 'zip'); },
  extract: async (zip, dest) => {
    const bin = own.binaryIn(dest, 'x64');
    fs.mkdirSync(path.dirname(bin), { recursive: true });
    fs.copyFileSync(process.env.FAKE_CHROME, bin);
    fs.chmodSync(bin, 0o755);
  }
};
const preinstall = async () => {
  await own.installVersion({ version: '159.0.8154.59', url: INDEX.channels.Stable.downloads.chrome[0].url }, 'x64', deps);
  downloads = 0;
};

const b = new Bridge();
b._log = (m) => out.log.push(String(m));
b._emitStatus = () => {};
b.running = true;
b._ownerClearMs = 50;
b._cdpWaitMs = 4000;
b._scheduleRestart = () => {};
b._legacyChromePath = () => process.env.LEGACY_MISSING === '1' ? null : process.env.FAKE_CHROME;
b._keychainProbe = () => process.env.FOREIGN === '1';
b._ownBrowserDeps = deps;
if (process.env.GIVE_UP) b._exportFailsBeforeGivingUp = parseInt(process.env.GIVE_UP, 10);

const seedCookies = () => {
  fs.mkdirSync(path.join(profile, 'Default', 'Network'), { recursive: true });
  fs.writeFileSync(path.join(profile, 'Default', 'Network', 'Cookies'), 'CHROME-KEYED-DB');
  fs.writeFileSync(path.join(profile, 'Last Version'), process.env.LAST_VERSION || '143.0.7499.170');
};

(async () => {
  if (scenario !== 'empty') seedCookies();
  if (process.env.PREINSTALL === '1') await preinstall();
  if (process.env.MARKER) own.writeMarker(JSON.parse(process.env.MARKER));
  if (scenario === 'interrupted') {
    const bk = path.join(own.root(), 'chrome-cookies-old');
    fs.mkdirSync(path.join(bk, 'Default', 'Network'), { recursive: true });
    fs.writeFileSync(path.join(bk, 'Default', 'Network', 'Cookies'), 'RESTORED-DB');
    fs.writeFileSync(path.join(own.root(), 'migration.json'), JSON.stringify({ backupDir: bk }));
    fs.rmSync(path.join(profile, 'Default', 'Network', 'Cookies'));
  }
  const runs = 1 + (parseInt(process.env.EXTRA_RUNS || '0', 10));
  for (let r = 0; r < runs; r++) {
    try {
      await b._launchChrome({});
      out.up = true;
    } catch (e) {
      out.up = false;
      out.error = String(e && e.message || e);
    }
    out['browser' + r] = b._browserView();
    if (b.chromeProc) { b.running = false; b._killProcs(); await sleep(150); b.running = true; }
  }
  out.browser = b._browserView();
  out.downloads = downloads;
  out.marker = own.readMarker();
  out.state = own.readState();
  out.migrationPending = fs.existsSync(path.join(own.root(), 'migration.json'));
  out.cookieDb = (() => { try { return fs.readFileSync(path.join(profile, 'Default', 'Network', 'Cookies'), 'utf8'); } catch (_e) { return null; } })();
  out.backups = (() => { try { return fs.readdirSync(own.root()).filter((n) => n.startsWith('chrome-cookies-')); } catch (_e) { return []; } })();
  out.backupDb = out.backups.length ? (() => { try { return fs.readFileSync(path.join(own.root(), out.backups.sort().slice(-1)[0], 'Default', 'Network', 'Cookies'), 'utf8'); } catch (_e) { return null; } })() : null;
  const pick = b._plainBrowser({});
  out.plain = pick;
  if (scenario === 'clean-after') {
    b._bringUp = async () => {};
    b._heartbeatOnce = async () => {};
    b._startActivityWatch = () => {};
    b._stopActivityWatch = () => {};
    b._spawnClean = (p, a) => { out.clean = { bin: p, argv: a }; return spawn('/bin/sleep', ['30']); };
    out.cleanR = await b.handleCommand({ id: 'c1', cmd: 'clean_signin', args: { url: 'https://accounts.google.com/' } });
    await b.handleCommand({ id: 'c2', cmd: 'end_clean_signin' });
  }
  b.running = false;
  console.log('RESULT ' + JSON.stringify(out));
  setTimeout(() => process.exit(0), 100);
})().catch((e) => { console.error(e); process.exit(1); });
"""

COOKIES = [
    {"name": "SID", "value": "abc", "domain": ".google.com", "path": "/", "expires": 1900000000,
     "size": 6, "httpOnly": True, "secure": True, "session": False, "sameSite": "None",
     "priority": "High", "sourceScheme": "Secure", "sourcePort": 443},
    {"name": "sess", "value": "s1", "domain": "app.example.com", "path": "/", "expires": -1,
     "size": 6, "httpOnly": False, "secure": True, "session": True},
    {"name": "pref", "value": "1", "domain": ".example.com", "path": "/x", "expires": 1900000000,
     "size": 5, "httpOnly": False, "secure": False, "session": False, "sameSite": "Lax"},
]


def _run(tmp_path: Path, scenario: str = "migrate", cookies=None, **extra) -> dict:
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    pk = fakebin / "pkill"
    pk.write_text(PKILL)
    pk.chmod(0o755)
    fake = tmp_path / "fake-chrome"
    fake.write_text(FAKE)
    fake.chmod(0o755)
    (tmp_path / "cookies.json").write_text(json.dumps(COOKIES if cookies is None else cookies))
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "HOME": str(home),
        "PATH": f"{fakebin}:{Path(NODE).parent}:/usr/bin:/bin",
        "BRIDGE_JS": str(BRIDGE_JS),
        "OWN_JS": str(OWN_JS),
        "FAKE_CHROME": str(fake),
        "FAKE_COOKIES": str(tmp_path / "cookies.json"),
        "RUN_LOG": str(tmp_path / "runs.log"),
        "SET_LOG": str(tmp_path / "set.log"),
        "PKILL_LOG": str(tmp_path / "pkill.log"),
        "SCENARIO": scenario,
        **{k: (json.dumps(v) if isinstance(v, dict) else str(v)) for k, v in extra.items()},
    }
    res = subprocess.run([NODE, "-e", HARNESS], capture_output=True, text=True,
                         timeout=90, env=env)
    line = [ln for ln in res.stdout.splitlines() if ln.startswith("RESULT ")]
    assert line, f"no result\nstdout={res.stdout[-3000:]}\nstderr={res.stderr[-3000:]}"
    out = json.loads(line[-1][len("RESULT "):])
    runs = tmp_path / "runs.log"
    out["runs"] = [json.loads(x) for x in runs.read_text().splitlines()] if runs.exists() else []
    sl = tmp_path / "set.log"
    out["set"] = [json.loads(x) for x in sl.read_text().splitlines()] if sl.exists() else []
    return out


def _is_cft(binpath: str) -> bool:
    return "Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing" in binpath


# ---- the migration ---------------------------------------------------------

def test_first_launch_installs_own_browser_and_carries_every_signin_over(tmp_path):
    out = _run(tmp_path)
    assert out["up"] is True, out["log"]
    assert out["downloads"] == 1
    # Run 1: the OLD Google Chrome, read-only export over its pipe.
    # Run 2: Neo's own browser, the real bridge.
    assert len(out["runs"]) == 2, out["runs"]
    export, bridge = out["runs"]
    assert not _is_cft(export["bin"]) and "--remote-debugging-pipe" in export["argv"]
    assert f"--user-data-dir={out['profileDir']}" in export["argv"]
    assert _is_cft(bridge["bin"]), bridge
    assert f"--user-data-dir={out['profileDir']}" in bridge["argv"]
    assert "--use-mock-keychain" not in bridge["argv"]
    # Every cookie arrived, session cookie without an expiry.
    names = sorted(c["name"] for c in out["set"])
    assert names == ["SID", "pref", "sess"]
    sess = next(c for c in out["set"] if c["name"] == "sess")
    assert "expires" not in sess
    sid = next(c for c in out["set"] if c["name"] == "SID")
    assert sid["expires"] == 1900000000 and sid["httpOnly"] and sid["sameSite"] == "None"
    assert "size" not in sid and "session" not in sid
    # The marker records it, the Chrome-keyed DB was moved aside (kept).
    m = out["marker"]
    assert m["browser"] == "cft" and m["keychain"] == "real"
    assert m["imported"] == 3 and m["failed"] == 0 and m["from"] == "chrome"
    assert out["cookieDb"] is None, "the Chrome-keyed cookie DB must not be left for CfT to misread"
    assert out["backupDb"] == "CHROME-KEYED-DB"
    assert out["migrationPending"] is False
    b = out["browser"]
    assert b["kind"] == "cft" and b["ownIdentity"] is True and b["version"] == "159.0.8154.59"
    assert b["migration"]["cookies"] == 3


def test_second_launch_goes_straight_to_own_browser(tmp_path):
    out = _run(tmp_path, EXTRA_RUNS=1)
    assert out["browser1"]["kind"] == "cft"
    # export + bridge, then just the bridge: Google Chrome never runs again.
    assert len(out["runs"]) == 3
    assert _is_cft(out["runs"][2]["bin"])
    assert out["downloads"] == 1


def test_no_cookies_means_no_old_chrome_at_all(tmp_path):
    out = _run(tmp_path, "empty")
    assert out["up"] is True
    assert len(out["runs"]) == 1 and _is_cft(out["runs"][0]["bin"])
    assert out["marker"]["browser"] == "cft" and out["marker"]["from"] == "empty"


def test_a_cookie_chrome_rejects_is_counted_not_fatal(tmp_path):
    bad = COOKIES + [{"name": "bad", "value": "x", "domain": ".x.com", "path": "/", "expires": -1, "session": True}]
    out = _run(tmp_path, cookies=bad)
    assert out["up"] is True
    assert sorted(c["name"] for c in out["set"]) == ["SID", "pref", "sess"]
    assert out["marker"]["imported"] == 3 and out["marker"]["failed"] == 1


def test_foreign_chromium_keychain_item_uses_mock_keychain_everywhere(tmp_path):
    out = _run(tmp_path, "clean-after", FOREIGN=1)
    assert out["marker"]["keychain"] == "mock"
    assert "--use-mock-keychain" in out["runs"][-1]["argv"]
    # The export through Google Chrome uses ITS real key: no mock there.
    assert "--use-mock-keychain" not in out["runs"][0]["argv"]
    # Every later plain window on the profile must use the same key.
    assert out["plain"]["args"] == ["--use-mock-keychain"]
    assert out["cleanR"]["ok"] is True, out["log"]
    assert _is_cft(out["clean"]["bin"])
    assert "--use-mock-keychain" in out["clean"]["argv"]
    assert out["clean"]["argv"][-1] == "https://accounts.google.com/"


def test_clean_signin_after_migration_opens_own_browser_not_google_chrome(tmp_path):
    out = _run(tmp_path, "clean-after")
    assert out["cleanR"]["ok"] is True, out["log"]
    assert _is_cft(out["clean"]["bin"])
    assert "--use-mock-keychain" not in out["clean"]["argv"]
    for flag in out["clean"]["argv"]:
        assert not flag.startswith("--remote-debugging")
    assert out["plain"]["own"] is True


# ---- keeping sessions when things go wrong ---------------------------------

def test_install_failure_keeps_google_chrome_and_every_cookie(tmp_path):
    out = _run(tmp_path, INDEX_FAIL=1)
    assert out["up"] is True
    assert len(out["runs"]) == 1 and not _is_cft(out["runs"][0]["bin"])
    assert out["marker"] is None
    assert out["cookieDb"] == "CHROME-KEYED-DB"
    b = out["browser"]
    assert b["kind"] == "chrome" and b["ownIdentity"] is False
    assert "index unreachable" in b["error"]
    assert out["plain"]["own"] is False


def test_export_failure_stays_on_chrome_until_the_retry_budget_is_spent(tmp_path):
    out = _run(tmp_path, FAKE_FAIL_EXPORT=1)
    assert out["up"] is True
    assert out["marker"] is None and out["cookieDb"] == "CHROME-KEYED-DB"
    assert out["state"]["exportFails"] == 1
    assert out["browser"]["kind"] == "chrome" and "retrying" in out["browser"]["error"]
    assert not _is_cft(out["runs"][-1]["bin"])


def test_export_failure_after_the_budget_moves_on_and_keeps_a_backup(tmp_path):
    out = _run(tmp_path, FAKE_FAIL_EXPORT=1, GIVE_UP=1)
    assert out["up"] is True
    assert _is_cft(out["runs"][-1]["bin"])
    assert out["marker"]["browser"] == "cft" and out["marker"]["imported"] == 0
    assert out["marker"]["lost"]
    assert out["backupDb"] == "CHROME-KEYED-DB"


def test_profile_from_a_newer_chrome_waits_for_a_newer_own_browser(tmp_path):
    out = _run(tmp_path, LAST_VERSION="170.0.7400.2")
    assert out["browser"]["kind"] == "chrome" and "older than the profile" in out["browser"]["error"]
    assert out["marker"] is None and out["cookieDb"] == "CHROME-KEYED-DB"


def test_interrupted_migration_restores_the_backup_and_redoes_it(tmp_path):
    out = _run(tmp_path, "interrupted", PREINSTALL=1)
    assert out["up"] is True
    assert out["marker"]["browser"] == "cft" and out["marker"]["imported"] == 3
    assert out["migrationPending"] is False
    # The newest backup holds the RESTORED DB, i.e. it was put back first.
    assert out["backupDb"] == "RESTORED-DB"
    assert any("interrupted" in ln for ln in out["log"])


def test_migrated_profile_never_falls_back_to_google_chrome(tmp_path):
    out = _run(tmp_path, "empty", INDEX_FAIL=1,
               MARKER={"browser": "cft", "keychain": "real"})
    assert out["up"] is False
    assert "Chrome for Testing" in out["error"]
    assert out["runs"] == []
    assert out["plain"] is None


def test_already_migrated_uses_installed_own_browser_without_network(tmp_path):
    out = _run(tmp_path, PREINSTALL=1, INDEX_FAIL=1,
               MARKER={"browser": "cft", "keychain": "real"})
    assert out["up"] is True and out["downloads"] == 0
    assert len(out["runs"]) == 1 and _is_cft(out["runs"][0]["bin"])


# ---- other platforms and opt-outs are unchanged -----------------------------

@pytest.mark.parametrize("plat", ["linux", "win32"])
def test_other_platforms_keep_the_old_path(tmp_path, plat):
    out = _run(tmp_path, FAKE_PLATFORM=plat)
    assert out["up"] is True
    assert out["downloads"] == 0 and out["marker"] is None
    assert len(out["runs"]) == 1 and not _is_cft(out["runs"][0]["bin"])


UNIT = r"""
Object.defineProperty(process, 'platform', { value: 'darwin' });
const fs = require('fs');
const path = require('path');
const own = require(process.env.OWN_JS);
const out = {};
out.wanted = [own.wanted({}), own.wanted({ bridgeBrowser: 'chrome' }), own.wanted({ chromePath: '/x' })];
out.bundle = own.BUNDLE_ID; out.keychain = own.KEYCHAIN_SERVICE;
const mk = (v, complete) => {
  const bin = own.binaryIn(path.join(own.root(), v), 'x64');
  fs.mkdirSync(path.dirname(bin), { recursive: true });
  fs.writeFileSync(bin, '');
  if (complete) fs.writeFileSync(path.join(own.root(), v, '.complete'), '');
};
mk('150.0.7000.1', true); mk('159.0.7100.1', true); mk('160.0.7200.1', false);
out.installed = own.installed('x64').map((i) => i.version);
(async () => {
  const idx = (url) => async () => ({ channels: { Stable: { version: '161.0.7300.1', downloads: { chrome: [{ platform: 'mac-x64', url }] } } } });
  try { await own.latestStable('x64', idx('https://evil.example.com/x.zip')); out.hostCheck = 'accepted'; } catch (e) { out.hostCheck = String(e.message); }
  // refresh: installs the newer Stable, keeps 2, never prunes the one in use.
  const inUse = own.binaryIn(path.join(own.root(), '150.0.7000.1'), 'x64');
  const deps = { arch: 'x64', inUse, fetchJson: idx('https://cft-fixture.googleapis.com/x.zip'),
    download: async (u, d) => fs.writeFileSync(d, 'z'),
    extract: async (z, d) => { const b = own.binaryIn(d, 'x64'); fs.mkdirSync(path.dirname(b), { recursive: true }); fs.writeFileSync(b, ''); } };
  out.refreshed = (await own.refresh(deps) || {}).version || null;
  out.afterRefresh = own.installed('x64').map((i) => i.version);
  out.refreshAgain = await own.refresh(Object.assign({}, deps, { fetchJson: async () => { throw new Error('should not be called'); } }));
  // ensure: a failure is sticky for a while (no download storm per launch).
  fs.rmSync(own.root(), { recursive: true, force: true });
  let calls = 0;
  const failing = { arch: 'x64', fetchJson: async () => { calls += 1; throw new Error('offline'); } };
  out.ensure1 = await own.ensure(failing);
  out.ensure2 = await own.ensure(failing);
  out.ensureCalls = calls;
  out.params = own.toCookieParams([{ name: 'a', value: 'b', domain: '.x.com', path: '/', expires: -1, session: true, size: 2 }, { name: '', domain: 'x' }]);
  console.log('RESULT ' + JSON.stringify(out));
})();
"""


def test_own_browser_module_units(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    res = subprocess.run([NODE, "-e", UNIT], capture_output=True, text=True, timeout=60,
                         env={"HOME": str(home), "OWN_JS": str(OWN_JS),
                              "PATH": f"{Path(NODE).parent}:/usr/bin:/bin"})
    line = [ln for ln in res.stdout.splitlines() if ln.startswith("RESULT ")]
    assert line, res.stderr[-3000:]
    out = json.loads(line[-1][len("RESULT "):])
    assert out["wanted"] == [True, False, False]
    assert out["bundle"] == "com.google.chrome.for.testing"
    assert out["keychain"] == "Chromium Safe Storage"
    assert out["installed"] == ["159.0.7100.1", "150.0.7000.1"], "an install without .complete is ignored"
    assert "unexpected CfT download host" in out["hostCheck"]
    assert out["refreshed"] == "161.0.7300.1"
    assert out["afterRefresh"] == ["161.0.7300.1", "159.0.7100.1", "150.0.7000.1"] or \
        out["afterRefresh"] == ["161.0.7300.1", "150.0.7000.1"]
    assert "150.0.7000.1" in out["afterRefresh"], "the install in use is never pruned"
    assert out["refreshAgain"] is None, "refresh is rate-limited to once a day"
    assert out["ensure1"] is None and out["ensure2"] is None and out["ensureCalls"] == 1
    assert out["params"] == [{"name": "a", "value": "b", "domain": ".x.com", "path": "/",
                               "secure": False, "httpOnly": False}]


# ---- server: the beat carries which browser runs ---------------------------

def test_presence_records_the_bridge_browser(monkeypatch, tmp_path):
    import sys
    sys.path.insert(0, str(REPO))
    from neo.core import devices as dv
    store = {}
    monkeypatch.setattr(dv, "_load_bridge", lambda: json.loads(json.dumps(store.get("d", {}))))
    monkeypatch.setattr(dv, "_write_bridge", lambda d: store.__setitem__("d", d))
    monkeypatch.setattr(dv, "_primary", lambda: "owner@example.com")
    dv.record_presence("dev1", label="Mac", owner_email="owner@example.com", version="0.9.4",
                       browser={"kind": "cft", "ownIdentity": True, "version": "159.0.8154.59",
                                "keychain": "real", "migration": {"cookies": 42, "failed": 1},
                                "junk": "x" * 5000})
    got = store["d"]["devices"]["dev1"]["bridge_browser"]
    assert got == {"kind": "cft", "own_identity": True, "version": "159.0.8154.59",
                   "keychain": "real", "migration": {"cookies": 42, "failed": 1}}
    # A sparse beat (an older app) keeps it.
    dv.record_presence("dev1", label="Mac", owner_email="owner@example.com")
    assert store["d"]["devices"]["dev1"]["bridge_browser"]["kind"] == "cft"
    assert dv._command_fields(store["d"]["devices"]["dev1"])["bridge_browser"]["own_identity"] is True
