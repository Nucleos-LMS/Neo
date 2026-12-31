'use strict';
// Self-updater. Keeps a Developer ID signature intact: a signed
// update is swapped in as shipped, and an unsigned one is refused on a
// Developer ID install instead of re-signed ad hoc (installMacSwap).
//
// electron-updater/Squirrel refuses unsigned apps, so we do it the pragmatic
// way: poll the server's manifest, and when a newer version exists, download
// the arch tgz, extract it, swap the installed app in place, and relaunch.
//
//   * macOS — swap the running bundle (mv aside, mv in, ad-hoc codesign
//     first, unless the update is Developer ID signed). A Neo.app archive replaces an Echo.app install with
//     /Applications/Neo.app (bundle.macTargetPath). Files downloaded by Node carry no com.apple.quarantine
//     attribute, so the swapped app launches without a Gatekeeper prompt.
//   * Windows — the running Echo.exe locks its own install dir, so the swap
//     runs from a detached cmd script AFTER the app exits: wait for our PID,
//     move the install dir aside, move the new one in, relaunch, clean up
//     (rolling back if the move-in fails). tar.exe (bsdtar) ships with
//     Windows 10 1803+, so the same tgz format works on both platforms.
//
// Once the app is signed + notarized (Apple Developer ID / Authenticode),
// replace this with electron-updater and delete the file.

const { app } = require('electron');
const { spawnSync, spawn } = require('child_process');
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');

const config = require('./config');
const bundle = require('./bundle');

// Half-hourly. A release should reach a Mac within the hour, not on the
// next working day: the check is one GET of a few-hundred-byte manifest, so
// asking 12x more often costs nothing worth counting.
const CHECK_INTERVAL_MS = 30 * 60 * 1000; // 30m
// How many consecutive holds before the update goes in anyway. The hold
// protects a window somebody is reading and a browser run in flight — neither
// of which lasts four hours. What DOES last is a leaked tab: once, an
// Air held every tick for a day because 30 abandoned pages from earlier runs
// sat on its bridge Chrome, and the build it was refusing to install was the
// one that fixes that Air's own bridge. A bounded hold turns "never" into
// "later"; the tap in the web app is the way to say "now".
const MAX_CONSECUTIVE_HOLDS = 8; // ~4h at the 30m cadence
// See makeTick: how long after launch the Echo.app -> Neo.app hop skips holds.
const MIGRATE_NO_HOLD_S = 300;
const UPDATES_DIR = path.join(config.CONFIG_DIR, 'updates');
// Written just before an update swap relaunches the app; the new build reads
// it back so Settings can show "last updated <when>".
const STAMP_PATH = path.join(config.CONFIG_DIR, 'update-state.json');

// In-memory updater state, surfaced to Settings via IPC (update:status).
const state = {
  current: null, // filled on first getState() (app not ready at require time)
  available: null, // newer version string, when the manifest has one
  lastCheckAt: null,
  lastInstalledAt: null,
  installing: false,
  error: null,
  // Why the last tick did NOT install, and how many ticks in a row it has
  // said so. Both ride the heartbeat: a Mac that is behind AND holding looks
  // exactly like a Mac that is up to date unless it says which it is.
  hold: null,
  heldTicks: 0,
  // The pending update is the Echo.app -> Neo.app hop (resolveUpdate).
  migrate: false,
  // macOS: how the RUNNING app is signed (getState).
  macSignature: null
};

// Called just before the app exits for a swap. main.js points this at the
// same shutdown the tray's Quit runs, because `app.exit()` — unlike
// app.quit() — does NOT fire 'before-quit', so nothing else kills the
// bridge's children. Leaving them alive is merely untidy on macOS and fatal
// on Windows: a running Chrome or cloudflared holds the install directory
// the swap is about to rename.
let preExit = null;
function onBeforeSwapExit(fn) {
  preExit = typeof fn === 'function' ? fn : null;
}

// Best effort, and bounded: a shutdown that wedges must not strand the user
// on the old build with a swap script already spinning.
async function runPreExit(log) {
  if (!preExit) return;
  try {
    await Promise.race([
      Promise.resolve(preExit()),
      new Promise((resolve) => setTimeout(resolve, 8000))
    ]);
  } catch (e) {
    if (log) log('Pre-update shutdown failed (continuing): ' + e.message);
  }
}

function readStamp() {
  try {
    const s = JSON.parse(fs.readFileSync(STAMP_PATH, 'utf8'));
    // Only meaningful if the stamp matches the running build (i.e. the swap
    // it recorded is the one we're living in).
    if (s && s.version === app.getVersion()) return s.at || null;
  } catch (_e) {
    /* no stamp yet */
  }
  return null;
}

// `extra` (mac): { bundle: 'Neo', renamedFrom: 'Echo' } when the swap moved
// the install to a new bundle name — lastSwapDidNotTake() checks the name,
// and main.js re-registers the login item once (takeRenameNote).
function writeStamp(version, extra) {
  try {
    fs.mkdirSync(path.dirname(STAMP_PATH), { recursive: true });
    fs.writeFileSync(
      STAMP_PATH,
      JSON.stringify(Object.assign({ version, at: new Date().toISOString() }, extra || {}))
    );
  } catch (_e) {
    /* best effort */
  }
}

// True when the last swap recorded version V and we are NOT running V: the
// install reported success and changed nothing. Installing again would
// download, swap and relaunch every half hour forever, taking the bridge
// down with it each time — so stop being silent and let a human see it.
function lastSwapDidNotTake() {
  try {
    const s = JSON.parse(fs.readFileSync(STAMP_PATH, 'utf8'));
    if (!s) return false;
    if (s.version && s.version !== app.getVersion()) return true;
    // A rename swap (Echo.app -> Neo.app) that relaunched the old bundle
    // would otherwise repeat every half hour at the same version.
    const name = installedBundleName();
    return !!(s.bundle && name && name !== s.bundle);
  } catch (_e) {
    return false;
  }
}

// The swap that started this process renamed the install (Echo.app ->
// Neo.app): returns the old name ONCE, then forgets it.
function takeRenameNote() {
  try {
    const s = JSON.parse(fs.readFileSync(STAMP_PATH, 'utf8'));
    if (!s || !s.renamedFrom || s.version !== app.getVersion()) return null;
    if (installedBundleName() !== s.bundle) return null;
    const from = s.renamedFrom;
    delete s.renamedFrom;
    fs.writeFileSync(STAMP_PATH, JSON.stringify(s));
    return from;
  } catch (_e) {
    return null;
  }
}

// A Windows swap runs AFTER this process is gone, so its failure has
// nowhere to be reported — the app that would have reported it no longer
// exists, and the one that replaces it is the old build with a clean slate.
// The script therefore leaves its reason on disk and the next launch reads
// it here, which is what puts it on the heartbeat and in front of a person
// (before this, a swap that failed looked identical to one that never ran:
// the prompt simply came back, forever).
const SWAP_FAIL_PATH = path.join(UPDATES_DIR, 'swap-failed.txt');
function readSwapFailure() {
  try {
    const txt = fs.readFileSync(SWAP_FAIL_PATH, 'utf8').trim();
    return txt ? txt.slice(0, 300) : null;
  } catch (_e) {
    return null;
  }
}
function clearSwapFailure() {
  try {
    fs.rmSync(SWAP_FAIL_PATH, { force: true });
  } catch (_e) { /* best effort */ }
}

function getState() {
  if (!state.current) {
    state.current = app.getVersion();
    state.lastInstalledAt = readStamp();
    // How the running Mac app is signed ("developer-id:<team>", "adhoc"...),
    // so a remote check can see a Developer ID install stay one.
    if (process.platform === 'darwin') {
      const root = installRoot();
      if (root) {
        try {
          const dv = spawnSync('codesign', ['-dv', '--verbose=2', root], { encoding: 'utf8', timeout: 10000 });
          state.macSignature = bundle.macSignatureLabel(String((dv && dv.stderr) || '') + String((dv && dv.stdout) || ''));
        } catch (_e) {
          state.macSignature = 'unknown';
        }
      }
    }
    const failed = readSwapFailure();
    if (failed && !state.error) state.error = failed;
  }
  return Object.assign({}, state);
}

function cmpVersions(a, b) {
  const pa = String(a || '').split('.').map((n) => parseInt(n, 10) || 0);
  const pb = String(b || '').split('.').map((n) => parseInt(n, 10) || 0);
  for (let i = 0; i < 3; i += 1) {
    if ((pa[i] || 0) !== (pb[i] || 0)) return (pa[i] || 0) > (pb[i] || 0) ? 1 : -1;
  }
  return 0;
}

// /Applications/Echo.app/Contents/MacOS/Echo -> /Applications/Echo.app
function appBundlePath() {
  if (process.platform !== 'darwin') return null;
  const m = process.execPath.match(/^(.*?\.app)(?=\/Contents\/MacOS\/)/);
  return m ? m[1] : null;
}

// The swappable install root for this platform, or null when running from a
// dev checkout (electron .), which must never be swapped.
//   darwin: the running bundle (/Applications/Echo.app or …/Neo.app)
//   win32:  the folder holding the running Echo.exe / Neo.exe
function installRoot() {
  if (process.platform === 'darwin') return appBundlePath();
  if (process.platform === 'win32') {
    if (!bundle.isInstalledWinExe(process.execPath)) return null;
    return path.dirname(process.execPath);
  }
  return null;
}

// "Echo" / "Neo" for the running mac bundle; null elsewhere (Windows keeps
// its install's exe name, see bundle.js).
function installedBundleName() {
  return bundle.macBundleName(appBundlePath());
}

// The manifest section this platform installs from: mac / win / neither.
function platformKey(platform) {
  const p = platform || process.platform;
  return p === 'darwin' ? 'mac' : p === 'win32' ? 'win' : null;
}

// The manifest's download URL for this platform+arch, or null when the
// server hasn't published a build for it (a mac-only release must not strand
// a Windows box in "update available" purgatory — no asset means no update).
function assetUrlFor(manifest, platform, arch) {
  const archKey = (arch || process.arch) === 'arm64' ? 'arm64' : 'x64';
  const key = platformKey(platform);
  const plat = key ? (manifest || {})[key] : null;
  if (!plat) return null;
  // 0.7.0+: the Neo-packaged archive. The plain keys stay Echo-shaped for
  // 0.6.x updaters, which can only swap in an Echo.app (publish_desktop.sh).
  const neo = plat.neo && typeof plat.neo === 'object' ? plat.neo[archKey] : null;
  return neo || plat[archKey] || null;
}

// The version published FOR THIS PLATFORM, or null when nothing is.
//
// The manifest carries ONE top-level `version`, which is a lie the moment a
// release goes out for one platform only: once, a Windows-only 0.6.3
// bumped it, and every Mac then computed "0.6.3 is available" against a
// manifest with no mac asset at all (Avery's mini, on 0.4.0, popped the
// dialog and its Install button could not do anything). A platform section
// may now carry its OWN `version`; the global stays the fallback, and a
// platform with no section at all is publishing nothing.
function versionFor(manifest, platform) {
  const key = platformKey(platform);
  const sect = key ? (manifest || {})[key] : null;
  if (!sect) return null;
  return sect.version || (manifest || {}).version || null;
}

// What installing `manifest` would actually do on this box:
//   { version, url }  — a newer build exists and can be fetched
//   { version: null } — nothing newer for us
//   { reason }        — it SAYS there's a newer version but there is no
//                       asset we could install. Never silent: the caller
//                       turns this into a visible error, because a button
//                       that returns quietly is indistinguishable from a
//                       broken one (Avery: "I press this and it
//                       doesn't restart or update").
//   { version, url, migrate: true } — same (or newer) version, but this Mac
//                       still runs as Echo.app and the server has a Neo.app
//                       archive: install it so the Mac ends up as Neo.app.
//                       A 0.6.x updater can only take the Echo-shaped
//                       archive, so this is the second, automatic hop.
function resolveUpdate(manifest, current, platform, arch, installedName) {
  const version = versionFor(manifest, platform);
  if (!version || cmpVersions(version, current) <= 0) {
    return renameUpdate(manifest, current, platform, arch, installedName) || { version: null };
  }
  const url = assetUrlFor(manifest, platform, arch);
  if (!url) {
    const p = platform || process.platform;
    const a = (arch || process.arch) === 'arm64' ? 'arm64' : 'x64';
    return { version, reason: `no ${p}/${a} build published for ${version}` };
  }
  return { version, url };
}

function renameUpdate(manifest, current, platform, arch, installedName) {
  if (platformKey(platform) !== 'mac' || installedName !== 'Echo') return null;
  const version = versionFor(manifest, platform);
  if (!version || cmpVersions(version, current) < 0) return null;
  const sect = (manifest || {}).mac || {};
  const archKey = (arch || process.arch) === 'arm64' ? 'arm64' : 'x64';
  const url = sect.neo && typeof sect.neo === 'object' ? sect.neo[archKey] : null;
  return url ? { version, url, migrate: true } : null;
}

// Remove leftovers from previous swaps (best effort, on startup).
function cleanupOldBundles(log) {
  const root = installRoot();
  if (!root) return;
  const dir = path.dirname(root);
  // Echo.app.old-<ts> next to the bundle (mac) / Echo.old-<ts> (windows).
  // A Mac now running as Neo.app also clears an Echo.app.old-<ts> left by
  // the rename swap.
  const bases = [path.basename(root)];
  if (process.platform === 'darwin') bases.push('Echo.app', 'Neo.app');
  const alt = bases.map((n) => n.replace(/\./g, '\\.')).join('|');
  const re = new RegExp('^(' + alt + ')\\.old-\\d+$');
  let names = [];
  try {
    names = fs.readdirSync(dir);
  } catch (_e) {
    return;
  }
  for (const n of names) {
    if (re.test(n)) {
      fs.rm(path.join(dir, n), { recursive: true, force: true }, () => {});
      if (log) log('Cleaning up old app bundle: ' + n);
    }
  }
  try {
    fs.rmSync(UPDATES_DIR, { recursive: true, force: true });
  } catch (_e) {
    /* ignore */
  }
}

// --- update integrity ---------------------------
// The archive this file installs runs with every grant the app holds
// (Accessibility, Screen Recording, Full Disk, Messages, the bridge token).
// Previously, the manifest could name ANY host, over plain http, and the
// download was untarred with no check at all. Three rules now:
//   1. The archive URL is the server's own origin: a "/path", or an absolute
//      https URL with exactly the server's origin. Anything else is refused.
//   2. The manifest carries `files: { "<archive name>": {sha256, size} }`
//      (tools/publish_desktop.sh writes it). No entry, wrong size or wrong
//      hash: refused BEFORE tar runs.
//   3. When the build pins a public key (desktop/update_pubkey.pem, ed25519),
//      the manifest must carry a valid manifest.json.sig over its exact
//      bytes. A second, spare key (desktop/update_pubkey_spare.pem) may be
//      pinned too: a signature by either one counts, so losing the first key
//      does not strand the installed apps. Rules 1-2 stop a network attacker and a stray host; only rule 3
//      stops someone who can write files on the server, which is why the
//      private key must live OFF the server (open decision for Avery).
const PUBKEY_PATHS = ['update_pubkey.pem', 'update_pubkey_spare.pem'].map((f) => path.join(__dirname, f));

// Every key file that holds anything. One that is not a real key still counts
// as pinned (it verifies nothing), so a damaged file never turns checking off.
function pinnedUpdateKeys() {
  const pems = [];
  for (const p of PUBKEY_PATHS) {
    try {
      const pem = fs.readFileSync(p, 'utf8');
      if (pem.trim()) pems.push(pem);
    } catch (_e) {
      /* not pinned */
    }
  }
  return pems;
}

// UNSIGNED UPDATES ARE OPT-IN. With no pinned key
// the only thing standing between "can write vulcan/static/desktop/ on the
// server" and "runs code with every macOS grant on every paired Mac" was the
// manifest's own sha256 list, which the same writer controls. So a build
// with no pinned key REFUSES to install an update unless it was built to
// allow that on purpose:
//   - desktop/update-policy.json {"allowUnsigned": true}, stamped by
//     tools/publish_desktop.sh only for a per-instance build published with
//     NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES=1 (the publisher's own paired fleet,
//     neo.release.desktop_local). A --neutral (public release) build never
//     carries it.
//   - or NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES=1 in the app's own environment.
// A pinned key always wins: then the manifest signature is required, full stop.
const POLICY_PATH = path.join(__dirname, 'update-policy.json');
const UNSIGNED_REFUSAL = 'update available but unsigned; signing key not pinned';

function unsignedUpdatesAllowed() {
  if (String(process.env.NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES || '').trim() === '1') return true;
  try {
    const p = JSON.parse(fs.readFileSync(POLICY_PATH, 'utf8'));
    return !!p && p.allowUnsigned === true;
  } catch (_e) {
    return false;
  }
}

// Throws UNSIGNED_REFUSAL when an install would rest on no signature at all.
function assertUpdateTrusted() {
  if (pinnedUpdateKeys().length) return true; // fetchManifest already verified it
  if (unsignedUpdatesAllowed()) return true;
  throw new Error(UNSIGNED_REFUSAL);
}

// true when `sigB64` is a valid ed25519 signature over `raw` by `pem`.
function verifyManifestSignature(raw, sigB64, pem) {
  if (!pem || !sigB64) return false;
  try {
    const sig = Buffer.from(String(sigB64).trim(), 'base64');
    if (sig.length !== 64) return false;
    return crypto.verify(null, Buffer.from(raw), crypto.createPublicKey(pem), sig);
  } catch (_e) {
    return false;
  }
}

// The absolute URL to download, or throw. `base` is the configured server.
function resolveAssetUrl(base, url) {
  const u = String(url || '');
  if (!u) throw new Error('update refused: manifest names no archive');
  let origin;
  try {
    origin = new URL(base).origin;
  } catch (_e) {
    throw new Error('update refused: bad server address');
  }
  if (u.startsWith('/')) {
    // "//host/x" is protocol-relative and "/\\host" is the same trick for
    // some parsers: a leading slash must be a path on OUR server.
    if (u.startsWith('//') || u.startsWith('/\\')) {
      throw new Error('update refused: archive URL is not on this server');
    }
    const abs = new URL(u, origin + '/');
    if (abs.origin !== origin) throw new Error('update refused: archive URL is not on this server');
    return abs.href;
  }
  let abs;
  try {
    abs = new URL(u);
  } catch (_e) {
    throw new Error('update refused: archive URL is not a URL');
  }
  if (abs.origin !== origin) {
    throw new Error('update refused: archive URL is not on this server (' + abs.origin + ')');
  }
  if (abs.username || abs.password) throw new Error('update refused: archive URL carries credentials');
  return abs.href;
}

// {sha256, size} the manifest pins for the archive at `url`, or throw.
function expectedDigest(manifest, url) {
  const files = (manifest || {}).files;
  let name = '';
  try {
    name = decodeURIComponent(new URL(url).pathname.split('/').pop() || '');
  } catch (_e) {
    name = '';
  }
  const ent = files && typeof files === 'object' && name ? files[name] : null;
  const sha = ent && typeof ent.sha256 === 'string' ? ent.sha256.toLowerCase() : '';
  const size = ent ? Number(ent.size) : NaN;
  if (!/^[0-9a-f]{64}$/.test(sha) || !Number.isInteger(size) || size <= 0) {
    throw new Error('update refused: manifest pins no sha256/size for ' + (name || 'the archive'));
  }
  return { sha256: sha, size };
}

// Throw unless `buf` is exactly what `expect` pins.
function checkDigest(buf, expect) {
  if (!expect) throw new Error('update refused: no digest to check against');
  if (buf.length !== expect.size) {
    throw new Error(`update refused: archive is ${buf.length} bytes, manifest says ${expect.size}`);
  }
  const got = crypto.createHash('sha256').update(buf).digest('hex');
  if (got !== expect.sha256) throw new Error('update refused: archive sha256 does not match the manifest');
  return true;
}

async function fetchManifest(base) {
  const res = await fetch(base + '/static/desktop/manifest.json', {
    headers: { 'Cache-Control': 'no-cache' }
  });
  if (!res.ok) throw new Error('manifest HTTP ' + res.status);
  const raw = await res.text();
  const pems = pinnedUpdateKeys();
  if (pems.length) {
    let sig = '';
    try {
      const sres = await fetch(base + '/static/desktop/manifest.json.sig', {
        headers: { 'Cache-Control': 'no-cache' }
      });
      if (sres.ok) sig = await sres.text();
    } catch (_e) {
      sig = '';
    }
    if (!pems.some((pem) => verifyManifestSignature(raw, sig, pem))) {
      throw new Error('update refused: manifest signature missing or invalid');
    }
  }
  return JSON.parse(raw);
}

async function downloadTo(url, dest, expect) {
  const res = await fetch(url);
  if (!res.ok) throw new Error('download HTTP ' + res.status);
  const buf = Buffer.from(await res.arrayBuffer());
  checkDigest(buf, expect);
  fs.mkdirSync(path.dirname(dest), { recursive: true });
  fs.writeFileSync(dest, buf);
  return dest;
}

// Why NOT to swap the app out from under its owner at this instant, or null
// when it's a fine moment. An install relaunches the process, so exactly two
// things can be destroyed by it: a window somebody is reading, and a browser
// run in flight on the bridge. Both are worth a 30-minute wait.
async function holdReason(cfg) {
  try {
    // Lazy require: this module is also driven headless by the tests.
    const { BrowserWindow } = require('electron');
    if (BrowserWindow && BrowserWindow.getAllWindows) {
      const open = BrowserWindow.getAllWindows().filter(
        (w) => w && !w.isDestroyed() && w.isVisible()
      );
      if (open.length) return 'a Neo window is open';
    }
  } catch (_e) {
    /* no window layer: nothing on screen to interrupt */
  }
  // The bridge's Chrome starts WINDOWLESS (--no-startup-window), so any page
  // target at all means something is using it — an app run, or a window the
  // user opened from the menu. Asking Chrome is the only signal there is: the
  // Chrome now speaks only over the bridge's private pipe, so the bridge
  // answers for it (setBridgeProbe). No probe wired: nothing to interrupt.
  void cfg;
  if (!bridgeProbe) return null;
  try {
    const pages = await Promise.race([
      Promise.resolve(bridgeProbe()),
      new Promise((r) => setTimeout(() => r([]), 1500))
    ]);
    const n = Array.isArray(pages) ? pages.length : 0;
    if (n) {
      const s = n === 1 ? '' : 's';
      return `a browser run is using the bridge (${n} tab${s} open)`;
    }
  } catch (_e) {
    /* the bridge could not answer: no run to interrupt */
  }
  return null;
}

// () => Promise<pageTarget[]>; main.js wires it to bridge.pageTargets().
let bridgeProbe = null;
function setBridgeProbe(fn) {
  bridgeProbe = typeof fn === 'function' ? fn : null;
}

// Check the manifest WITHOUT installing. Returns the newer version string,
// or null. Updates `state` for the Settings panel either way.
async function checkOnce(log) {
  getState();
  state.lastCheckAt = new Date().toISOString();
  state.error = null;
  const root = installRoot();
  if (!root) {
    if (log) log('Updater: not running from an installed build (dev mode) — skipping.');
    return null;
  }
  const base = require('./server').base();
  if (!base) throw new Error('no server configured (Settings > Server)');
  const manifest = await fetchManifest(base);
  const found = resolveUpdate(manifest, app.getVersion(), undefined, undefined,
    installedBundleName());
  state.migrate = !!found.migrate;
  if (!found.version || found.reason) {
    state.available = null;
    // A manifest that advertises a version it has no asset for is a publish
    // bug, not "up to date" — say so in the log instead of going quiet.
    if (found.reason && log) log('Update check: ' + found.reason + '.');
    return null;
  }
  state.available = found.version;
  if (!pinnedUpdateKeys().length && !unsignedUpdatesAllowed()) {
    state.error = UNSIGNED_REFUSAL;
    if (log) log(`Update ${found.version}: ${UNSIGNED_REFUSAL}.`);
  }
  if (log) {
    log(found.migrate
      ? `Update available: ${found.version} as Neo.app (replaces Echo.app)`
      : `Update available: ${app.getVersion()} -> ${found.version}`);
  }
  return found.version;
}

// Download + swap + relaunch. The actual "install" — reached from the
// periodic check when auto-update is on (the default), and from the dialog
// or the Settings button when it is off.
async function installUpdate(log) {
  if (state.installing) return false;
  const root = installRoot();
  if (!root) throw new Error('not running from an installed build');
  const base = require('./server').base();
  if (!base) throw new Error('no server configured (Settings > Server)');
  const manifest = await fetchManifest(base);
  const current = app.getVersion();
  const found = resolveUpdate(manifest, current, undefined, undefined, installedBundleName());
  if (found.reason) {
    // Loud on purpose. This used to `return false` and the caller — the
    // dialog's Install button, or the tap in the web app — showed nothing
    // at all.
    state.available = null;
    state.error = found.reason;
    if (log) log('Update install refused: ' + found.reason + '.');
    throw new Error(found.reason);
  }
  if (!found.version) {
    state.available = null;
    return false;
  }
  try {
    assertUpdateTrusted();
  } catch (e) {
    // Keep state.available: the Settings panel still shows there IS a newer
    // build, next to the reason it will not install.
    state.error = String(e.message || e);
    if (log) log('Update install refused: ' + state.error + '.');
    throw e;
  }
  const archKey = process.arch === 'arm64' ? 'arm64' : 'x64';
  // Refuse a foreign/plain-http archive and one the manifest pins no hash
  // for BEFORE anything is downloaded.
  let url;
  let expect;
  try {
    url = resolveAssetUrl(base, found.url);
    expect = expectedDigest(manifest, url);
  } catch (e) {
    state.available = null;
    state.error = String(e.message || e);
    if (log) log('Update install refused: ' + state.error + '.');
    throw e;
  }
  state.installing = true;
  if (log) log(`Update ${current} -> ${found.version}: downloading…`);

  const tgz = path.join(UPDATES_DIR, `update-${found.version}-${archKey}.tgz`);
  try {
    await downloadTo(url, tgz, expect);
    const staging = path.join(UPDATES_DIR, `staging-${found.version}-${archKey}`);
    fs.rmSync(staging, { recursive: true, force: true });
    fs.mkdirSync(staging, { recursive: true });
    // tar handles the tgz on BOTH platforms: bsdtar ships with Windows 10
    // 1803+ as C:\Windows\System32\tar.exe.
    const untar = spawnSync('tar', ['-xzf', tgz, '-C', staging], { stdio: 'ignore' });
    if (untar.status !== 0) throw new Error('tar extract failed');
    if (process.platform === 'win32') {
      return await installWinSwap(root, staging, tgz, found.version, log);
    }
    return await installMacSwap(root, staging, tgz, found.version, log);
  } catch (e) {
    state.installing = false;
    state.error = String(e && e.message ? e.message : e);
    if (log) log('Update install failed: ' + state.error);
    throw e;
  }
}

// Windows swap: the running Echo.exe locks its own install dir (a file being
// executed cannot be deleted, and its directory cannot be renamed), so the
// swap runs from a detached cmd script AFTER this process exits. The script
// waits for our PID, moves the install dir aside, moves the staged one in,
// relaunches the app, and cleans up — rolling back and relaunching the OLD
// build if the move-in fails, so a bad download never leaves the machine
// with no Neo at all.
// `codesign -dv` (it reports on stderr) plus, only when that names a
// Developer ID, `codesign --verify --deep --strict` for the whole seal.
function codesignReport(appPath) {
  const dv = spawnSync('codesign', ['-dv', '--verbose=2', appPath], { encoding: 'utf8' });
  const text = String((dv && dv.stderr) || '') + String((dv && dv.stdout) || '');
  let verify = null;
  if (/Authority=Developer ID Application:/.test(text)) {
    const v = spawnSync('codesign', ['--verify', '--deep', '--strict', appPath], { stdio: 'ignore' });
    verify = v ? v.status : null;
  }
  return { dv: text, verify };
}

// The escape hatch for a deliberate downgrade of a Developer ID install to
// an ad-hoc build (the app's own environment only: a file inside a signed
// bundle cannot be edited without breaking its seal).
function signatureDowngradeAllowed() {
  return String(process.env.NEO_DESKTOP_ALLOW_SIGNATURE_DOWNGRADE || '').trim() === '1';
}

// Swap a downloaded mac bundle in for the RUNNING install at `root`, then
// relaunch the new executable. A Neo.app archive replacing an Echo.app goes
// in at .../Neo.app and the Echo.app is moved aside and removed, so the Mac
// is left with exactly one app and it says Neo (bundle.macTargetPath).
async function installMacSwap(root, staging, tgz, version, log) {
  // Neo.app (0.7.0+) or Echo.app (earlier) — either goes into the KEPT
  // install path; see bundle.js.
  const staged = bundle.stagedMacBundle(staging);
  if (!staged) throw new Error('downloaded archive has no Neo.app or Echo.app');
  const newApp = staged.app;

  // Ad-hoc sign the fresh bundle BEFORE swapping it in. The server packages
  // on Linux, which leaves the bundle's code signature invalid — and on
  // Apple Silicon the kernel refuses to exec an invalidly-signed binary
  // (the app would swap in and then never launch again). codesign ships
  // with macOS, no dev tools needed.
  //
  // ...with a STABLE designated requirement (bundle.macSignSteps):
  // without it macOS ties every privacy grant to this one build, and the next
  // update voids Accessibility / Screen Recording / Full Disk Access again.
  let bundleId = null;
  let needs = null;
  try {
    const plist = fs.readFileSync(path.join(newApp, 'Contents', 'Info.plist'), 'utf8');
    bundleId = bundle.plistBundleId(plist);
    needs = bundle.plistMinimumSystem(plist);
  } catch (e) {
    if (log) log('Could not read the update\'s Info.plist: ' + (e && e.message));
  }
  if (!bundleId && log) {
    log('No bundle id in the update: signing without a stable requirement (macOS grants will not carry over).');
  }
  // An app built for a newer macOS would be swapped in and then never open,
  // with the working one already deleted. Refuse before anything moves.
  const has = typeof process.getSystemVersion === 'function' ? process.getSystemVersion() : '';
  if (needs && has && cmpVersions(has, needs) < 0) {
    spawn('rm', ['-rf', tgz, staging], { stdio: 'ignore', detached: true }).unref();
    throw new Error(`Neo ${version} needs macOS ${needs} or newer. This Mac has macOS ${has}, so it keeps the version it has.`);
  }
  // A release that is already Developer ID signed (and notarized) is kept
  // exactly as shipped: re-signing it ad hoc would void the notarization and
  // the TCC grants tied to the team id (bundle.hasDeveloperIdSignature). And
  // a Developer ID install is never DOWNGRADED to ad hoc by an update that
  // lacks one: the decision weighs the running app's signature
  // too (bundle.macUpdateSignDecision). A refusal throws BEFORE anything
  // moves, so the signed app keeps running and state.error says why.
  const stagedSig = codesignReport(newApp);
  const runningSig = codesignReport(root);
  const decision = bundle.macUpdateSignDecision({
    app: newApp,
    bundleId,
    stagedDv: stagedSig.dv,
    stagedVerify: stagedSig.verify,
    runningDv: runningSig.dv,
    runningVerify: runningSig.verify,
    allowDowngrade: signatureDowngradeAllowed()
  });
  if (decision.action === 'refuse') {
    spawn('rm', ['-rf', tgz, staging], { stdio: 'ignore', detached: true }).unref();
    throw new Error(decision.reason);
  }
  if (decision.reason && log) log(decision.reason + '.');
  const steps = decision.steps;
  if (decision.action === 'keep' && log) log('Update carries a valid Developer ID signature: keeping it (no ad-hoc re-sign).');
  for (let i = 0; i < steps.length; i++) {
    const sign = spawnSync('codesign', steps[i], { stdio: 'ignore' });
    if (sign.status !== 0) {
      if (i === 0) throw new Error('ad-hoc codesign of the update failed');
      // Step 1 already left a valid, launchable signature; losing step 2
      // costs grant persistence, not the update.
      if (log) log('codesign with a stable requirement failed (status ' + sign.status + '); grants may not carry over.');
    }
  }

  // Swap: move the running bundle aside, move the new one into place. mv(1)
  // handles the cross-volume case (~ vs /Applications) that fs.rename can't.
  const target = bundle.macTargetPath(root, newApp);
  const stamp = Date.now();
  const old = root + '.old-' + stamp;
  // A Neo.app already sitting next to the Echo.app being replaced (a fresh
  // download beside an old install) is moved aside too: one app, not two.
  let sibling = null;
  if (target !== root && fs.existsSync(target)) {
    sibling = target + '.old-' + stamp;
    const s = spawnSync('mv', [target, sibling], { stdio: 'ignore' });
    if (s.status !== 0) throw new Error('could not move the existing ' + path.basename(target) + ' aside');
  }
  const restoreSibling = () => {
    if (sibling) spawnSync('mv', [sibling, target], { stdio: 'ignore' });
  };
  if (log) {
    log(target === root
      ? 'Update downloaded — swapping app and relaunching.'
      : `Update downloaded — replacing ${path.basename(root)} with ${path.basename(target)} and relaunching.`);
  }
  const aside = spawnSync('mv', [root, old], { stdio: 'ignore' });
  if (aside.status !== 0) {
    restoreSibling();
    throw new Error('could not move current app aside');
  }
  const put = spawnSync('mv', [newApp, target], { stdio: 'ignore' });
  if (put.status !== 0) {
    spawnSync('mv', [old, root], { stdio: 'ignore' }); // roll back
    restoreSibling();
    throw new Error('could not install new app');
  }
  const trash = [old, tgz, staging];
  if (sibling) trash.push(sibling);
  spawn('rm', ['-rf', ...trash], { stdio: 'ignore', detached: true }).unref();
  const from = bundle.macBundleName(root);
  const to = bundle.macBundleName(target);
  // the relaunched build reads this back
  writeStamp(version, to ? Object.assign({ bundle: to }, from !== to ? { renamedFrom: from } : {}) : null);
  // Same reason as the Windows swap: app.exit() skips 'before-quit', so
  // without this the old build's Chrome and cloudflared outlive it and the
  // relaunched app fights its own orphans for the profile and the port.
  await runPreExit(log);
  // Name the executable: the new bundle's, at wherever it went.
  app.relaunch({ execPath: bundle.macExecPath(target, staged.exeName) });
  app.exit(0);
  return true;
}

async function installWinSwap(root, staging, tgz, version, log) {
  fs.mkdirSync(UPDATES_DIR, { recursive: true });
  const staged = bundle.stagedWinBundle(staging);
  if (!staged) throw new Error('downloaded archive has no Neo.exe or Echo.exe');
  const newDir = staged.dir;
  // Keep the exe name this install already has, so its shortcuts and its
  // Add/Remove Programs entry keep resolving (bundle.js).
  const installedExe = ['Neo.exe', 'Echo.exe'].find((n) => fs.existsSync(path.join(root, n)));
  const exeName = bundle.adoptWinExeName(staged, installedExe);
  // This swap replaces the install DIRECTORY, so anything the installer put
  // there that isn't part of the build goes with it. The uninstaller is the
  // one such file: lose it and Add/Remove Programs keeps a Neo entry whose
  // UninstallString points at nothing.
  for (const extra of bundle.WIN_UNINSTALLERS) {
    const from = path.join(root, extra);
    try {
      if (fs.existsSync(from)) fs.copyFileSync(from, path.join(newDir, extra));
    } catch (e) {
      if (log) log(`Could not carry ${extra} into the update: ${e.message}`);
    }
  }
  const old = root + '.old-' + Date.now();
  const exe = path.join(root, exeName);
  const script = path.join(UPDATES_DIR, `swap-${version}.cmd`);
  const logPath = path.join(UPDATES_DIR, `swap-${version}.log`);
  // The script's own account of itself. A swap failure used to be invisible
  // from both ends — the app that could report it had exited, and the script
  // wrote nowhere — so "the update hangs" came with no way to tell a locked
  // directory from a bad download (diagnosed off screenshots of
  // two console windows). Every step now says what it did, here.
  const lines = [
    '@echo off',
    `echo [%date% %time%] swap to ${version} starting, waiting for pid ${process.pid}`,
    'set TRIES=0',
    ':wait',
    // The pid is space-delimited in tasklist output; anchor on the spaces so
    // pid 123 never matches a lingering pid 1234.
    `tasklist /FI "PID eq ${process.pid}" 2>nul | findstr /r /c:" ${process.pid} " >nul || goto gone`,
    'set /a TRIES+=1',
    // ~60s. The app exits in well under a second; anything longer is wedged,
    // and an unbounded loop here is a console window that spins for the rest
    // of the session telling the user nothing.
    'if %TRIES% GEQ 60 (',
    `  echo [%time%] pid ${process.pid} still alive after 60s — forcing it`,
    `  taskkill /F /PID ${process.pid} >nul 2>&1`,
    '  goto gone',
    ')',
    'ping -n 2 127.0.0.1 >nul',
    'goto wait',
    ':gone',
    'set MOVES=0',
    ':moveaside',
    `move /Y "${root}" "${old}" >nul 2>&1 && goto movein`,
    'set /a MOVES+=1',
    // Windows refuses to rename a directory that any live process is sitting
    // in or holding a handle on. Neo's own children are shut down before we
    // get here, but the OS can lag behind a process exit (and an indexer or
    // AV scan takes its own moment), so give it a few seconds rather than
    // failing the whole update over a transient lock.
    'if %MOVES% LSS 10 (',
    '  ping -n 2 127.0.0.1 >nul',
    '  goto moveaside',
    ')',
    `echo [%time%] FAILED: could not move "${root}" aside — something still holds it`,
    `> "${SWAP_FAIL_PATH}" echo Update to ${version} failed: the install folder was locked by another process. Quit the app fully and reinstall from your server's install page.`,
    'goto fail',
    ':movein',
    `move /Y "${newDir}" "${root}" >nul 2>&1`,
    'if errorlevel 1 (',
    `  echo [%time%] FAILED: could not move the new build in — rolling back`,
    `  move /Y "${old}" "${root}" >nul 2>&1`,
    `  > "${SWAP_FAIL_PATH}" echo Update to ${version} failed: the new build could not be moved into place. Reinstall from your server's install page.`,
    '  goto fail',
    ')',
    `echo [%time%] swapped in ${version} — relaunching`,
    `del /q "${SWAP_FAIL_PATH}" 2>nul`,
    `start "" "${exe}"`,
    `rd /s /q "${old}" 2>nul`,
    `del /q "${tgz}" 2>nul`,
    `rd /s /q "${staging}" 2>nul`,
    'exit /b 0',
    ':fail',
    `echo [%time%] relaunching the old build`,
    `start "" "${exe}"`,
    'exit /b 1'
  ];
  fs.writeFileSync(script, lines.join('\r\n'));
  writeStamp(version); // the relaunched build reads this back
  if (log) log('Update downloaded — swapping app and relaunching.');
  // Kill the bridge's children FIRST. They are the reason this swap used to
  // fail: spawned from the install directory, outliving an app.exit() that
  // skips 'before-quit', and holding the folder open against the move above.
  await runPreExit(log);
  launchSwapScript(script, logPath);
  app.exit(0);
  return true;
}

// Run the swap script detached, with its output in a log and WITHOUT a
// console window.
//
// `windowsHide` does not apply to a detached child: Node asks for a new
// console for it, which is why two black cmd windows appeared on screen
// during an update instead of nothing. They are worse than ugly — a console
// in QuickEdit mode (the Windows 11 default) PAUSES the script when someone
// clicks in it, so the window a confused user clicks on is a window they
// just froze. wscript runs the same script with window style 0.
function launchSwapScript(script, logPath) {
  // cmd's own quoting rule: wrap the WHOLE command line in one more pair of
  // quotes and it stops eating the inner ones.
  const cmdLine = `cmd /c ""${script}" > "${logPath}" 2>&1"`;
  const vbs = script.replace(/\.cmd$/, '.vbs');
  try {
    // VBS escapes a quote by doubling it. Window style 0 = hidden.
    const vbsLiteral = '"' + cmdLine.replace(/"/g, '""') + '"';
    fs.writeFileSync(
      vbs,
      `CreateObject("WScript.Shell").Run ${vbsLiteral}, 0, False\r\n`
    );
    spawn('wscript.exe', ['//B', '//Nologo', vbs], {
      cwd: UPDATES_DIR,
      stdio: 'ignore',
      detached: true,
      windowsHide: true
    }).unref();
    return;
  } catch (_e) {
    /* fall through — a visible window beats no update at all */
  }
  // cwd MUST be outside the install dir: the detached cmd would otherwise
  // inherit Neo's cwd (the install dir itself) and its open directory
  // handle would make the script's own `move` of that dir fail.
  spawn('cmd.exe', ['/c', script], {
    cwd: UPDATES_DIR,
    stdio: 'ignore',
    detached: true,
    windowsHide: true
  }).unref();
}

// Periodic check.
//
// When a newer version exists the app installs it ITSELF and relaunches
// (Avery: "can we make the Mac app auto refresh though?"). That
// supersedes the prompt-first rule, which charged a tap per
// release to a machine whose owner is usually not in the room — and left
// Macs sitting on old builds for days, which is how a fix nobody installed
// looks exactly like a fix that did not work.
//
// Three things still stand in the way of a silent swap, and all three are
// deliberate:
//   - `autoUpdate: false` in Settings restores the old prompt.
//   - holdReason() defers while a window is open or a run is in flight; the
//     next tick asks again.
//   - an auto-install that FAILS falls back to the prompt for that version
//     instead of repeating the same failure every half hour, and so does a
//     swap that reported success without changing the running version.
// One pass of that logic, with its three collaborators injectable so a test
// can drive the REAL decision tree without a .app bundle, a tarball or
// codesign (none of which exist on the box that runs the suite).
function makeTick(log, onUpdateAvailable, deps) {
  const d = deps || {};
  const check = d.check || checkOnce;
  const hold = d.hold || holdReason;
  const install = d.install || installUpdate;
  const loadCfg = d.loadConfig || config.load;
  const stuck = d.swapDidNotTake || lastSwapDidNotTake;
  const isMigration = d.isMigration || (() => !!state.migrate);
  const uptime = d.uptime || (() => process.uptime());
  let promptedFor = null;
  let autoFailedFor = null;
  return async function tick() {
    try {
      const v = await check(log);
      if (!v) {
        state.hold = null;
        state.heldTicks = 0;
        return;
      }
      const cfg = loadCfg();
      if (cfg.autoUpdate !== false && v !== autoFailedFor && !stuck()) {
        // The Echo.app -> Neo.app hop right after an update relaunch is not
        // held: it is the second half of the update that just happened, and
        // holding it for an open window would leave the Mac saying "Echo"
        // for hours. Later in a session it waits like any update.
        const why = isMigration() && uptime() < MIGRATE_NO_HOLD_S ? null : await hold(cfg);
        if (why && state.heldTicks < MAX_CONSECUTIVE_HOLDS) {
          state.hold = why;
          state.heldTicks += 1;
          if (log) log(`Update ${v} is ready — holding, ${why}.`);
          return;
        }
        if (why && log) {
          log(`Update ${v} held ${state.heldTicks} times (${why}) — installing anyway.`);
        }
        state.hold = null;
        state.heldTicks = 0;
        try {
          await install(log); // relaunches the app on success
          return;
        } catch (_e) {
          // install() recorded the reason in state.error and logged it.
          // Don't repeat it silently; let the owner see it.
          autoFailedFor = v;
        }
      }
      if (v !== promptedFor) {
        promptedFor = v;
        if (onUpdateAvailable) onUpdateAvailable(v);
      }
    } catch (e) {
      state.error = String(e && e.message ? e.message : e);
      if (log) log('Update check failed: ' + state.error);
    }
  };
}

// What to ask about automatic updates, given the saved config (pure, so the
// suite drives the shipped rule). Avery: "app should have auto
// update option and prompt user for it if not on with an option to not show
// this message again".
//   - launch: 'offer' when auto-update is OFF and the person has not ticked
//     "Don't show this again"; otherwise null (nothing to ask).
//   - update prompt: whether it carries the "Always install updates
//     automatically" checkbox (same condition: off, not dismissed).
function autoUpdateAsk(cfg) {
  const c = cfg || {};
  if (c.autoUpdate !== false) return null;
  if (c.autoUpdateAskDismissed === true) return null;
  return 'offer';
}

// The web app's "Update" button, arriving down the heartbeat. A person
// looking at Settings asked for this one, so it skips BOTH gates a background
// update respects: `autoUpdate: false` (they just said yes) and holdReason
// (the thing being protected from interruption is theirs to interrupt).
//
// {force: true} (0.8.8+): when there is NOTHING newer to install,
// relaunch anyway. Before this, an Update tap on a Mac already on the
// published version was a silent no-op (installUpdate returns false), so a
// wedged app with a dead browser had no remote way back at all: the Mac mini
// sat 17 hours on 0.8.5 with a crash-looping Chrome. NOTE an
// app OLDER than 0.8.8 ignores the flag; it only ever installs a newer build.
async function updateNow(log, opts) {
  state.hold = null;
  state.heldTicks = 0;
  const force = !!(opts && opts.force);
  if (log) log('Update requested from Neo — installing now' + (force ? ' (forced).' : '.'));
  // An install already in flight relaunches by itself; never cut it short.
  if (state.installing) return false;
  const installed = await installUpdate(log);
  if (installed || !force || state.installing) return installed;
  if (log) log('Already on the published version; relaunching as asked.');
  await relaunchSelf(log);
  return 'relaunched';
}

// Same exit path an update swap takes: the pre-exit hook (main.js shutdown()
// stops Chrome and cloudflared), then relaunch this same binary. Injectable
// so a test can see it called without the process exiting.
let relaunchSelf = async (log) => {
  await runPreExit(log);
  app.relaunch();
  app.exit(0);
};
function setRelaunchForTest(fn) {
  relaunchSelf = fn;
}

function start(log, onUpdateAvailable) {
  cleanupOldBundles(log);
  const tick = makeTick(log, onUpdateAvailable);
  // First check shortly after launch (don't block startup), then on cadence.
  setTimeout(tick, 30 * 1000);
  setInterval(tick, CHECK_INTERVAL_MS);
}

module.exports = {
  resolveAssetUrl,
  expectedDigest,
  checkDigest,
  verifyManifestSignature,
  unsignedUpdatesAllowed,
  assertUpdateTrusted,
  UNSIGNED_REFUSAL,
  fetchManifest,
  downloadTo,
  start,
  onBeforeSwapExit,
  checkOnce,
  installUpdate,
  installWinSwap,
  installMacSwap,
  signatureDowngradeAllowed,
  updateNow,
  setRelaunchForTest,
  getState,
  cmpVersions,
  appBundlePath,
  installRoot,
  assetUrlFor,
  versionFor,
  resolveUpdate,
  platformKey,
  holdReason,
  setBridgeProbe,
  lastSwapDidNotTake,
  takeRenameNote,
  installedBundleName,
  renameUpdate,
  makeTick,
  autoUpdateAsk,
  CHECK_INTERVAL_MS,
  MAX_CONSECUTIVE_HOLDS
};
