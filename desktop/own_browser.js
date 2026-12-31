'use strict';
// The bridge's OWN browser on macOS: Chrome for Testing, installed by Neo.
//
// WHY: with Neo installed, a user could not sign in to Google in their own
// Chrome.
//
// Up to 0.9.3 the bridge ran /Applications/Google Chrome.app — the SAME app
// bundle as the person's own Chrome — as a second instance on its own
// --user-data-dir with --remote-debugging-pipe. macOS LaunchServices knows
// apps by bundle id, not by process, so both instances were one app
// (com.google.Chrome) to it. The bridge starts at login, windowless, before
// the person ever opens Chrome; from then on a Dock click, Cmd-Tab, or a link
// opened from Mail/Slack is delivered to the RUNNING com.google.Chrome —
// Neo's automation-attached instance. Google then refuses sign-in there
// ("This browser or app may not be secure"), and the person's real Chrome
// never even starts. Neo had, in effect, taken over their Chrome.
//
// The fix is a different app identity, not different flags: Chrome for
// Testing (Google's signed + notarized automation build, bundle id
// com.google.chrome.for.testing, its own Dock icon) installed into Neo's own
// config dir. LaunchServices then never confuses the two, and the person's
// Chrome is never the Neo instance.
//
// THE COOKIE KEY (the reason this is more than a path swap). Chrome encrypts
// cookies with a key from the login Keychain: "Chrome Safe Storage" for
// Google Chrome, "Chromium Safe Storage" for every non-Chrome-branded build,
// CfT included (components/os_crypt/common/keychain_password_mac.mm keys it
// on GOOGLE_CHROME_BRANDING, which CfT does not set). Pointing CfT at the
// existing profile would silently drop every saved login. So the bridge
// exports the cookies through the OLD Chrome's own CDP (it decrypts them for
// us — no Keychain prompt, no password), then imports them into CfT, once.
// See Bridge._migrateToOwnBrowser. Site storage (localStorage, IndexedDB) is
// not encrypted and stays in place; Chrome-saved passwords and autofill
// cards are encrypted and do not carry over (Neo keeps those in its vault).
//
// macOS only. Windows and Linux key the process singleton on the user-data
// dir and the taskbar identity on the profile path, so a second chrome.exe
// on its own profile never captures the person's own Chrome there; they
// keep using the installed Chrome exactly as before.

const fs = require('fs');
const path = require('path');
const https = require('https');
const { spawn, spawnSync } = require('child_process');

const config = require('./config');

const CFT_INDEX =
  'https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions-with-downloads.json';
const APP_NAME = 'Google Chrome for Testing';
const BUNDLE_ID = 'com.google.chrome.for.testing';
const KEYCHAIN_SERVICE = 'Chromium Safe Storage';
const REFRESH_EVERY_MS = 24 * 60 * 60 * 1000;
const FAIL_BACKOFF_MS = 30 * 60 * 1000;
const KEEP_INSTALLS = 2;

function root() {
  return path.join(config.CONFIG_DIR, 'browser');
}

/** Use the own browser at all? macOS only, and a person can opt out
 *  (bridgeBrowser: "chrome") or pin a binary (chromePath) in config.json. */
function wanted(cfg) {
  const c = cfg || {};
  if (process.platform !== 'darwin') return false;
  if (c.bridgeBrowser === 'chrome') return false;
  if (c.chromePath) return false;
  return true;
}

/** The Mac's NATIVE architecture. Under Rosetta process.arch says x64 on an
 *  Apple Silicon Mac; an x64 CfT would then run emulated for no reason. */
function macArch(run) {
  const sys = run || spawnSync;
  try {
    const r = sys('sysctl', ['-n', 'hw.optional.arm64'], { encoding: 'utf8' });
    if (r && r.status === 0 && String(r.stdout).trim() === '1') return 'arm64';
  } catch (_e) { /* fall through */ }
  return process.arch === 'arm64' ? 'arm64' : 'x64';
}

function platformKey(arch) {
  return arch === 'arm64' ? 'mac-arm64' : 'mac-x64';
}

function binaryIn(versionDir, arch) {
  return path.join(versionDir, `chrome-${platformKey(arch)}`, `${APP_NAME}.app`,
    'Contents', 'MacOS', APP_NAME);
}

function cmpVersion(a, b) {
  const pa = String(a).split('.').map((n) => parseInt(n, 10) || 0);
  const pb = String(b).split('.').map((n) => parseInt(n, 10) || 0);
  for (let i = 0; i < Math.max(pa.length, pb.length); i++) {
    const d = (pa[i] || 0) - (pb[i] || 0);
    if (d) return d < 0 ? -1 : 1;
  }
  return 0;
}

function major(v) {
  return parseInt(String(v || '').split('.')[0], 10) || 0;
}

/** Completed installs, newest first: [{version, dir, path}]. An install is
 *  complete only once its .complete stamp is written (after extraction and a
 *  binary check), so a half-extracted download is never launched. */
function installed(arch) {
  const a = arch || macArch();
  let names = [];
  try {
    names = fs.readdirSync(root());
  } catch (_e) {
    return [];
  }
  const out = [];
  for (const n of names) {
    if (!/^\d+(\.\d+)+$/.test(n)) continue;
    const dir = path.join(root(), n);
    const bin = binaryIn(dir, a);
    if (fs.existsSync(path.join(dir, '.complete')) && fs.existsSync(bin)) {
      out.push({ version: n, dir, path: bin });
    }
  }
  return out.sort((x, y) => cmpVersion(y.version, x.version));
}

function newestInstalled(arch) {
  return installed(arch)[0] || null;
}

function getJson(url) {
  return new Promise((resolve, reject) => {
    const req = https.get(url, { timeout: 30000 }, (res) => {
      if ((res.statusCode || 0) !== 200) {
        res.resume();
        return reject(new Error(`HTTP ${res.statusCode} from ${url}`));
      }
      let body = '';
      res.setEncoding('utf8');
      res.on('data', (c) => { body += c; });
      res.on('end', () => {
        try { resolve(JSON.parse(body)); } catch (e) { reject(e); }
      });
    });
    req.on('timeout', () => req.destroy(new Error('index request timed out')));
    req.on('error', reject);
  });
}

/** Google's current Stable CfT for this Mac: {version, url}. */
async function latestStable(arch, fetchJson) {
  const idx = await (fetchJson || getJson)(CFT_INDEX);
  const st = idx && idx.channels && idx.channels.Stable;
  const plat = platformKey(arch);
  const dl = st && st.downloads && (st.downloads.chrome || []).find((d) => d.platform === plat);
  if (!st || !st.version || !dl || !dl.url) throw new Error(`no Stable ${plat} build in the CfT index`);
  if (!/^https:\/\/[a-z0-9.-]+\.googleapis\.com\//.test(dl.url)) {
    throw new Error(`unexpected CfT download host: ${dl.url}`);
  }
  return { version: st.version, url: dl.url };
}

/** ditto keeps the framework's symlinks and the code signature intact; plain
 *  unzip of a .app is how you get "app is damaged". */
function extractZip(zip, dest) {
  return new Promise((resolve, reject) => {
    const p = spawn('/usr/bin/ditto', ['-x', '-k', zip, dest], { stdio: 'ignore' });
    p.on('error', reject);
    p.on('exit', (code) => (code === 0 ? resolve() : reject(new Error(`ditto exited ${code}`))));
  });
}

function rmrf(p) {
  try { fs.rmSync(p, { recursive: true, force: true }); } catch (_e) { /* ignore */ }
}

/** Download + extract one version. Returns the install. Throws on failure
 *  and leaves nothing half-done behind. */
async function installVersion(rel, arch, deps) {
  const d = deps || {};
  const say = d.log || (() => {});
  const download = d.download || require('./chrome_setup').download;
  const extract = d.extract || extractZip;
  fs.mkdirSync(root(), { recursive: true });
  const finalDir = path.join(root(), rel.version);
  const tmp = path.join(root(), `.partial-${rel.version}-${process.pid}`);
  rmrf(tmp);
  fs.mkdirSync(tmp, { recursive: true });
  try {
    const zip = path.join(tmp, 'cft.zip');
    say(`Installing Neo's own browser (Chrome for Testing ${rel.version}) so your own Chrome stays yours…`);
    await download(rel.url, zip, say);
    const x = path.join(tmp, 'x');
    fs.mkdirSync(x);
    await extract(zip, x);
    rmrf(zip);
    if (!fs.existsSync(binaryIn(x, arch))) throw new Error('the CfT archive had no browser binary');
    rmrf(finalDir);
    fs.renameSync(x, finalDir);
    fs.writeFileSync(path.join(finalDir, '.complete'), new Date().toISOString());
    say(`Neo's own browser is installed (Chrome for Testing ${rel.version}).`);
    return { version: rel.version, dir: finalDir, path: binaryIn(finalDir, arch) };
  } finally {
    rmrf(tmp);
  }
}

function readState() {
  try {
    return JSON.parse(fs.readFileSync(path.join(root(), 'state.json'), 'utf8')) || {};
  } catch (_e) {
    return {};
  }
}

function writeState(patch) {
  const next = Object.assign(readState(), patch);
  fs.mkdirSync(root(), { recursive: true });
  fs.writeFileSync(path.join(root(), 'state.json'), JSON.stringify(next, null, 2));
  return next;
}

let inFlight = null;
let failedUntil = 0;

/** An installed own browser, installing the current Stable when there is
 *  none. Null on failure (sticky for 30 min). Never throws. */
async function ensure(deps) {
  const d = deps || {};
  const say = d.log || (() => {});
  const arch = d.arch || macArch();
  const have = newestInstalled(arch);
  if (have) return have;
  if (d.allow === false) return null;
  if (Date.now() < failedUntil) return null;
  if (inFlight) return inFlight;
  inFlight = (async () => {
    try {
      const rel = await latestStable(arch, d.fetchJson);
      const got = await installVersion(rel, arch, d);
      writeState({ lastCheckAt: Date.now(), lastError: null });
      return got;
    } catch (e) {
      failedUntil = Date.now() + FAIL_BACKOFF_MS;
      const msg = String(e && e.message ? e.message : e);
      try { writeState({ lastError: msg, lastErrorAt: Date.now() }); } catch (_e) { /* ignore */ }
      say(`Could not install Neo's own browser: ${msg}`);
      return null;
    } finally {
      inFlight = null;
    }
  })();
  return inFlight;
}

/** CfT has no auto-updater: Neo is its updater. At most once a day, fetch a
 *  newer Stable in the background; the NEXT browser launch picks it up (the
 *  newest complete install always wins, so a profile never goes back a
 *  version). Old installs beyond KEEP_INSTALLS are pruned, never the one in
 *  use. Never throws. */
async function refresh(deps) {
  const d = deps || {};
  const now = d.now || Date.now();
  const arch = d.arch || macArch();
  const st = readState();
  if (st.lastCheckAt && now - st.lastCheckAt < REFRESH_EVERY_MS) return null;
  if (inFlight) return null;
  try {
    writeState({ lastCheckAt: now });
    const rel = await latestStable(arch, d.fetchJson);
    const have = newestInstalled(arch);
    let got = null;
    if (!have || cmpVersion(rel.version, have.version) > 0) {
      inFlight = installVersion(rel, arch, d);
      try { got = await inFlight; } finally { inFlight = null; }
    }
    prune(arch, d.inUse);
    return got;
  } catch (e) {
    const msg = String(e && e.message ? e.message : e);
    try { writeState({ lastError: msg, lastErrorAt: now }); } catch (_e) { /* ignore */ }
    if (d.log) d.log(`Own-browser update check failed: ${msg}`);
    return null;
  }
}

function prune(arch, inUse) {
  const all = installed(arch);
  for (const inst of all.slice(KEEP_INSTALLS)) {
    if (inUse && inUse.startsWith(inst.dir + path.sep)) continue;
    rmrf(inst.dir);
  }
}

// ---------------------------------------------------------------------------
// The profile's identity marker: which browser's Keychain key its cookies are
// encrypted with right now. Absent = Google Chrome's (every pre-0.9.4 profile).

function markerPath() {
  return path.join(root(), 'profile-identity.json');
}

function readMarker() {
  try {
    const m = JSON.parse(fs.readFileSync(markerPath(), 'utf8'));
    return m && typeof m === 'object' ? m : null;
  } catch (_e) {
    return null;
  }
}

function writeMarker(m) {
  fs.mkdirSync(root(), { recursive: true });
  fs.writeFileSync(markerPath(), JSON.stringify(m, null, 2));
}

/** Chrome's cookie DBs inside a profile dir (Network/Cookies since Chrome 96,
 *  the profile root before that), with their journals. Default profile only:
 *  the bridge never creates another. */
function cookieFiles(profileDir) {
  const base = path.join(profileDir, 'Default');
  return ['Network/Cookies', 'Network/Cookies-journal', 'Cookies', 'Cookies-journal']
    .map((rel) => path.join(base, rel));
}

function hasCookies(profileDir) {
  return cookieFiles(profileDir).some((f) => {
    try { return fs.statSync(f).size > 0; } catch (_e) { return false; }
  });
}

/** The Chrome version that last wrote the profile ("Last Version"), or null.
 *  A Chrome refuses a profile from a NEWER major, so CfT must be >= this. */
function profileVersion(profileDir) {
  try {
    return fs.readFileSync(path.join(profileDir, 'Last Version'), 'utf8').trim() || null;
  } catch (_e) {
    return null;
  }
}

/** Does a "Chromium Safe Storage" item already exist in the login Keychain?
 *  Attributes only (no -w): reading metadata never prompts. If one exists, a
 *  Chromium build (or an old Playwright run) made it and CfT is not on its
 *  access list — using the real Keychain would put a "wants to use your
 *  confidential information" prompt in front of the person on every launch.
 *  Then the profile uses Chromium's built-in mock keychain instead (the flag
 *  Playwright and Puppeteer pass on macOS). Decided once per profile and
 *  recorded in the marker: switching later would strand the cookies. */
function foreignKeychainItem(run) {
  const sys = run || spawnSync;
  try {
    const r = sys('/usr/bin/security', ['find-generic-password', '-s', KEYCHAIN_SERVICE],
      { encoding: 'utf8', timeout: 5000 });
    return !!r && r.status === 0;
  } catch (_e) {
    return false;
  }
}

/** Chrome's Storage.getCookies objects -> Storage.setCookies params. */
function toCookieParams(cookies) {
  const out = [];
  for (const c of cookies || []) {
    if (!c || !c.name || !c.domain) continue;
    const p = {
      name: c.name,
      value: c.value == null ? '' : String(c.value),
      domain: c.domain,
      path: c.path || '/',
      secure: !!c.secure,
      httpOnly: !!c.httpOnly
    };
    if (c.sameSite) p.sameSite = c.sameSite;
    if (!c.session && typeof c.expires === 'number' && c.expires > 0) p.expires = c.expires;
    if (c.priority) p.priority = c.priority;
    if (c.sourceScheme) p.sourceScheme = c.sourceScheme;
    if (typeof c.sourcePort === 'number') p.sourcePort = c.sourcePort;
    if (c.partitionKey && typeof c.partitionKey === 'object') p.partitionKey = c.partitionKey;
    out.push(p);
  }
  return out;
}

module.exports = {
  APP_NAME,
  BUNDLE_ID,
  CFT_INDEX,
  KEYCHAIN_SERVICE,
  KEEP_INSTALLS,
  REFRESH_EVERY_MS,
  binaryIn,
  cmpVersion,
  cookieFiles,
  ensure,
  extractZip,
  foreignKeychainItem,
  hasCookies,
  installVersion,
  installed,
  latestStable,
  macArch,
  major,
  markerPath,
  newestInstalled,
  platformKey,
  profileVersion,
  prune,
  readMarker,
  readState,
  refresh,
  root,
  toCookieParams,
  wanted,
  writeMarker,
  writeState,
  _resetForTest() { inFlight = null; failedUntil = 0; }
};
