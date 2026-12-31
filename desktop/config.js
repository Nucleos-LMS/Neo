'use strict';
// Config store for Neo Desktop.
//
// Persists to ~/.neo-desktop/config.json (chmod 600). Holds the shared
// secret (ECHO_DESKTOP_SECRET) and a few tunables. The secret is NEVER
// logged anywhere — see redact().
const fs = require('fs');
const os = require('os');
const path = require('path');

const HOME = os.homedir();
// The folder name. Installs made before the open-source rename keep their
// data in ~/.echo-desktop: the paired-device token, the update state and a
// Chrome profile holding the person's signed-in sessions. That folder is
// used as-is and never moved (moving a Chrome profile under a running Chrome
// loses its lock and its sessions). Only a machine that has neither folder
// starts fresh in ~/.neo-desktop.
const CONFIG_DIR_NAME = '.neo-desktop';
const LEGACY_CONFIG_DIR_NAME = '.echo-desktop';
const CONFIG_DIR_NAMES = [CONFIG_DIR_NAME, LEGACY_CONFIG_DIR_NAME];

function resolveConfigDir(home, exists) {
  const has = exists || fs.existsSync;
  const current = path.join(home, CONFIG_DIR_NAME);
  const legacy = path.join(home, LEGACY_CONFIG_DIR_NAME);
  if (has(current)) return current;
  if (has(legacy)) return legacy;
  return current;
}

const CONFIG_DIR = resolveConfigDir(HOME);

// Electron's own per-app folder (cookies and storage of the Neo window, the
// single-instance lock) is named after package.json "name". It was
// "echo-desktop" through 0.8.x, so an existing install's signed-in window
// lives in <appData>/echo-desktop. main.js pins userData through this before
// anything touches it: keep that folder if it exists, else the new name.
const USER_DATA_DIR_NAME = 'neo-desktop';
const LEGACY_USER_DATA_DIR_NAME = 'echo-desktop';

function resolveUserDataDir(appData, exists) {
  const has = exists || fs.existsSync;
  const current = path.join(appData, USER_DATA_DIR_NAME);
  const legacy = path.join(appData, LEGACY_USER_DATA_DIR_NAME);
  if (has(current)) return current;
  if (has(legacy)) return legacy;
  return current;
}
const CONFIG_PATH = path.join(CONFIG_DIR, 'config.json');
// Dedicated Chrome profile so we never fight the user's main Chrome lock.
// The user logs into LinkedIn/X/etc ONCE in this profile; those sessions
// persist here for automation.
const CHROME_PROFILE_DIR = path.join(CONFIG_DIR, 'chrome-profile');

const DEFAULTS = {
  // Local brake on the remote terminal (terminal.js). True = never ask Neo for commands.
  terminalPaused: false,
  // This install's server origin. Empty by default: the installer, pairing or
  // Settings fills it, else the publish-time stamp (server.js) — never a
  // hostname baked into the code.
  serverBase: '',
  // The shared secret the server checks (env ECHO_DESKTOP_SECRET on the server).
  secret: '',
  // (No CDP port: the bridge Chrome speaks over a private pipe and the only
  // way in is the token-gated loopback gate, on an ephemeral port. A stale
  // `cdpPort` in an old config.json is read and ignored, and dropped on the
  // next save.)
  // Heartbeat cadence in ms (server TTL is 75s; 30s gives a wide margin).
  heartbeatMs: 30000,
  // Start the browser bridge automatically when the app launches.
  autoStartBridge: false,
  // Does this device keep its bridge running? TRI-STATE on purpose:
  //   true  — the user started it (or ticked the setting)
  //   false — the user stopped it; respect that, don't start it again
  //   null  — never said either way: a PAIRED device runs its bridge,
  //           because that is what pairing a device is for.
  // Set when the user starts the bridge, cleared when they stop it, so a
  // relaunch (a self-update, a reboot, a crash) restores what they chose
  // instead of coming back dark with nobody in the room to notice.
  bridgeWanted: null,
  // Install a new version by itself and relaunch, instead of asking first.
  // ON by default: this is a background agent, and the person who would tap
  // "Install" is by construction usually not at the machine.
  autoUpdate: true,
  // The person turned auto-update OFF and then ticked "Don't show this again"
  // on the "Turn on automatic updates?" prompt. Only that
  // prompt stops; Settings still has the switch and updates still offer.
  autoUpdateAskDismissed: false,
  // Optional explicit Chrome executable path (auto-detected if empty).
  chromePath: '',
  // Windows: if the machine has no Chrome, download Google's own installer
  // and install it per-user (no admin prompt) instead of failing the bridge.
  // Set false to keep Neo from installing anything.
  autoInstallChrome: true,
  // How Neo's server reaches the bridge's CDP gate (0.9.0):
  // 'relay' = over this app's own authenticated WebSocket to Neo (default);
  // 'tunnel' = the old trycloudflare quick tunnel, kept as a fallback for one
  // release. Env NEO_CDP_TRANSPORT overrides.
  cdpTransport: 'relay',
  // Close idle automation pages in the bridge Chrome (page_reaper.js, 4214).
  pageReaper: true,
  pageReaperIdleMinutes: 30,
  pageReaperMaxIdle: 8,
  // Optional explicit cloudflared path (auto-detected on PATH if empty).
  cloudflaredPath: '',
  // Old Neo/Echo copies (old_copies.js): "Don't ask again", and the version
  // that last ran the launch check (it runs once per new version).
  oldCopiesDontAsk: false,
  // The last remote command (restart_browser / reset_browser_profile /
  // relaunch_app) and its result. Written before a relaunch_app exits so the
  // new process can report it on its first beat. null = none yet.
  lastRemoteCommand: null,
  oldCopiesCheckedVersion: '',
  // The person switched "Open Neo at login" OFF (tray menu). Every launch of
  // a paired app re-asserts open-at-login (setup_check.shouldEnsureLoginItem)
  // — a login item lost to a rename, a reinstall or a macOS reset is how a
  // Mac came back from a reboot with no Neo — EXCEPT when this is true.
  openAtLoginDisabled: false,
  // What Neo last saw macOS report for the login item, and the app version
  // that last checked it at launch (setup_check.loginItemDecision): "on last
  // time, off now, no update in between" is how Neo knows the PERSON turned
  // it off in System Settings, and leaves it off.
  openAtLoginSeenOn: false,
  openAtLoginVersion: ''
};

function ensureDir() {
  try {
    fs.mkdirSync(CONFIG_DIR, { recursive: true, mode: 0o700 });
  } catch (_e) {
    /* best effort */
  }
}

function load() {
  ensureDir();
  let onDisk = {};
  try {
    onDisk = JSON.parse(fs.readFileSync(CONFIG_PATH, 'utf8'));
  } catch (_e) {
    onDisk = {};
  }
  return Object.assign({}, DEFAULTS, onDisk);
}

function save(partial) {
  ensureDir();
  const merged = Object.assign({}, load(), partial || {});
  // Only persist known keys.
  const out = {};
  for (const k of Object.keys(DEFAULTS)) out[k] = merged[k];
  const tmp = CONFIG_PATH + '.tmp';
  fs.writeFileSync(tmp, JSON.stringify(out, null, 2), { mode: 0o600 });
  fs.renameSync(tmp, CONFIG_PATH);
  try {
    fs.chmodSync(CONFIG_PATH, 0o600);
  } catch (_e) {
    /* windows: chmod is a no-op-ish; fine */
  }
  return out;
}

// Redact the secret for any log line. Never print the raw value.
function redact(cfg) {
  const c = Object.assign({}, cfg || {});
  if (c.secret) c.secret = '***set***';
  return c;
}

// Should the bridge come up on this launch?
//
// Pairing is the consent: an unpaired app has nothing to publish and never
// starts. A paired one does, unless its owner turned the bridge off — the
// device was paired precisely so Neo could reach a browser on it, and the
// person who would notice it came back dark is, by construction, often not
// in the room. An explicit choice always wins over the default.
function shouldStartBridge(cfg) {
  const c = cfg || load();
  if (!c.secret) return false;
  if (typeof c.bridgeWanted === 'boolean') return c.bridgeWanted;
  return true;
}

module.exports = {
  CONFIG_DIR,
  CONFIG_DIR_NAME,
  LEGACY_CONFIG_DIR_NAME,
  CONFIG_DIR_NAMES,
  resolveConfigDir,
  USER_DATA_DIR_NAME,
  LEGACY_USER_DATA_DIR_NAME,
  resolveUserDataDir,
  shouldStartBridge,
  CONFIG_PATH,
  CHROME_PROFILE_DIR,
  DEFAULTS,
  load,
  save,
  redact
};
