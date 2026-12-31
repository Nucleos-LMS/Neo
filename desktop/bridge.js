'use strict';
// Neo Desktop — AUTOMATION BRIDGE
//
// Runs a real Chrome on the user's machine (their own connection, a
// dedicated signed-in profile), exposes it over an OUTBOUND cloudflared tunnel, and
// heartbeats the public tunnel URL to Neo's server at POST
// /api/desktop/register every ~30s. When Neo starts a browser session it does
// Playwright `connect_over_cdp(<tunnel url>)` and reuses this Chrome's
// existing signed-in context, so automation runs from the user's own machine
// and connection instead of the server.
//
// The bridge is an EventEmitter used in-process by main.js. It emits:
//   'status'  (StatusObject)  — whenever anything changes (drives the tray)
//   'log'     (string)        — human-readable line (secrets are NEVER included)
//
// SEALED. Chrome has NO TCP debugging port. It is launched with
// --remote-debugging-pipe and only this process holds the pipe. The one
// endpoint that reaches it is the gate in cdp_gate.js: 127.0.0.1, an
// ephemeral port, and every HTTP request and WebSocket upgrade must carry
// `Authorization: Bearer <token>`. The token is minted per bridge start, held
// in memory, and handed to the server inside the already-authenticated
// heartbeat (cdp_token). Why: the old fixed port 9222 was shared by every OS
// user on one machine, the bridge adopted whatever Chrome answered there, and
// CDP itself has no auth, so on a two-user Mac one person's app drove the
// other person's signed-in Chrome, and the tunnel URL alone was full control.
// A Chrome this app did not spawn is never adopted.
//
// TRANSPORT (0.9.0). How the server reaches the gate:
//   relay  (default) the app opens an authenticated WebSocket to Neo's own
//          server (/ws/desktop/cdp-relay, see cdp_relay.js) and the server
//          dials the gate THROUGH it. No third party, no per-IP rate limit,
//          no hostname that changes on every restart.
//   tunnel (fallback, one release) the old trycloudflare quick tunnel.
//          Chosen by config `cdpTransport: 'tunnel'` or env
//          NEO_CDP_TRANSPORT=tunnel, and automatically when the server
//          answers the relay upgrade with 404 (a server without the relay).
//
// Other notes:
//   * cloudflared tunnels to the gate port. The gate builds its advertised
//     webSocketDebuggerUrl from the request's (forwarded) Host, so no
//     --http-host-header trick is needed any more.
//   * A dedicated --user-data-dir avoids the SingletonLock fight with the
//     user's everyday Chrome.
//   * trycloudflare quick-tunnels get a NEW random hostname on every restart;
//     the heartbeat re-publishes whatever the current URL is, so rotation is
//     transparent to the server (it just uses the latest cdp_url).

const { EventEmitter } = require('events');
const { spawn } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');

const config = require('./config');
const { ensureChrome } = require('./chrome_setup');
const ownBrowser = require('./own_browser');
const { PipeTransport, Multiplexer, CdpGate, mintToken } = require('./cdp_gate');
const { RelayClient, relayUrl } = require('./cdp_relay');
const { PageReaper } = require('./page_reaper');

/** 'relay' (default) or 'tunnel' (the quick-tunnel fallback). */
function cdpTransport(cfg) {
  const env = String(process.env.NEO_CDP_TRANSPORT || '').trim().toLowerCase();
  const want = env || String((cfg && cfg.cdpTransport) || '').trim().toLowerCase();
  return want === 'tunnel' ? 'tunnel' : 'relay';
}
const RELAY_BACKOFF_FIRST_MS = 2000;
const RELAY_BACKOFF_CAP_MS = 60000;

/** How this machine AND this OS user appear in Neo's Devices list. Two people
 *  sharing one Mac used to show up as two identical hostnames. */
function deviceLabel() {
  let user = '';
  try {
    user = os.userInfo().username || '';
  } catch (_e) {
    user = '';
  }
  return user ? `${os.hostname()} · ${user}` : os.hostname();
}

const TRYCLOUDFLARE_RE = /https:\/\/[a-z0-9-]+\.trycloudflare\.com/i;

// Where long-lived children (Chrome, cloudflared) are started FROM. Never the
// install directory: see the spawn sites below. config.CONFIG_DIR always
// exists by the time a bridge starts, and os.tmpdir() is the fallback.
const NEUTRAL_CWD = (() => {
  for (const d of [config.CONFIG_DIR, os.tmpdir()]) {
    try {
      fs.mkdirSync(d, { recursive: true });
      return d;
    } catch (_e) { /* try the next one */ }
  }
  return undefined; // inherit, as before — better than refusing to start
})();
// A tunnel that dies younger than this never really worked (its URL is
// minted over HTTPS before the edge connection is proven) — recover it on a
// backoff with --protocol http2, not instantly. Overridable so a test can
// classify a seconds-old tunnel without waiting minutes.
const SHORT_TUNNEL_LIFE_MS =
  Number(process.env.ECHO_SHORT_TUNNEL_LIFE_MS || '') || 120000;

// BROWSER SELF-HEAL (0.8.8). Once, the Mac mini's bridge
// Chrome crashed at 10:28 PM and every relaunch after it died the same way,
// "Chrome exited before its pipe answered (code=null signal=SIGABRT)", every
// ~6.5s for 17+ hours. The app stayed online and beat in, so nothing looked
// wrong, and there was no remote way to fix it: the only cure was a person at
// the Mac. A Chrome that aborts at startup with a profile the bridge owns is
// almost always the profile's fault (a stale Singleton lock from a Chrome that
// did not exit cleanly, a corrupt GPU/shader cache, a session file that
// crashes on restore), so the restart loop now walks a ladder instead of
// repeating the same launch forever:
//
//   fails 1-2  relaunch on a backoff (5s, 10s, 20s ... capped at 5 min)
//   fail  3+   clear-locks: kill any Chrome still holding the Neo profile,
//              delete Singleton{Lock,Socket,Cookie}. Repeated on every later try.
//   fail  5    drop-crash-state: move the crash-prone, rebuildable parts of the
//              profile (crash dumps, GPU/shader/code caches, saved session and
//              tabs) aside. Cookies, logins and site storage are KEPT, so the
//              sites the bridge is signed in to stay signed in.
//   fail  7    fresh-profile: move the whole profile aside to a dated backup
//              and start clean. This DOES sign the bridge out of every site,
//              which is why it is the last rung, but a working browser that
//              needs a sign-in beats a dead one nobody can reach.
//
// Then it keeps retrying at the cap forever (never gives up), and every step
// is in the bridge log and in the heartbeat (bridge.recovery) so the Devices
// panel says "browser recovering (attempt 4, cleared locks)" rather than
// nothing. A Chrome that stays up for CHROME_HEALTHY_MS ends the streak.
const CHROME_HEALTHY_MS =
  Number(process.env.NEO_CHROME_HEALTHY_MS || '') || 60000;
const RESTART_BACKOFF_FIRST_MS = 5000;
const RESTART_BACKOFF_CAP_MS = 5 * 60000;
const PROFILE_BACKUPS_KEPT = 3;
// Rebuildable profile state that is the usual reason a Chrome aborts at
// startup. Paths are relative to the profile dir. Deliberately NOT here:
// Cookies, Login Data, Local Storage, IndexedDB, Preferences, Web Data -
// the signed-in state the bridge exists to keep.
const CRASH_PRONE_PATHS = [
  'Crashpad',
  'GrShaderCache',
  'ShaderCache',
  'GraphiteDawnCache',
  'component_crx_cache',
  'Default/GPUCache',
  'Default/DawnCache',
  'Default/DawnGraphiteCache',
  'Default/DawnWebGPUCache',
  'Default/Code Cache',
  'Default/Sessions',
  'Default/Current Session',
  'Default/Current Tabs',
  'Default/Last Session',
  'Default/Last Tabs'
];
// Singleton* are the POSIX locks (symlinks); 'lockfile' is Windows' one.
const SINGLETON_FILES = ['SingletonLock', 'SingletonSocket', 'SingletonCookie', 'lockfile'];

function stamp(now) {
  const d = new Date(now || Date.now());
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}-` +
    `${p(d.getHours())}${p(d.getMinutes())}${p(d.getSeconds())}`;
}

/** Remove a path that may be a dangling symlink (SingletonLock on macOS and
 *  Linux is a symlink to "host-pid", which existsSync calls missing). */
function removeLink(p) {
  try {
    fs.lstatSync(p);
  } catch (_e) {
    return false;
  }
  fs.rmSync(p, { force: true, recursive: true });
  return true;
}

/** Describe how cloudflared died. A bare 'it exited' is the one message
 *  that cannot be acted on: exit code 1 (it refused), a signal (something
 *  killed it) and code 0 (it thought it was done) are three different
 *  problems with three different fixes, and the distinction costs one
 *  string. */
function exitReason(code, signal) {
  const how = signal
    ? `killed by ${signal}`
    : code === null || code === undefined
      ? 'exited'
      : `exited with code ${code}`;
  return `cloudflared ${how} before a tunnel URL appeared`;
}

// CLEAN SIGN-IN (0.9.3). Google refuses to sign in to a Chrome that
// runs under automation ("This browser or app may not be secure"), and the
// bridge Chrome ALWAYS runs with --remote-debugging-pipe. Cookies live in the
// profile, not the process, so a sign-in done in the SAME profile with no pipe
// survives the relaunch with one. These are that relaunch's rules.
const CLEAN_SIGNIN_DEFAULT_MINS = 20;
const CLEAN_SIGNIN_MAX_MINS = 60;

/** The only URLs a clean sign-in may open: http(s), no credentials in the
 *  URL, bounded. Throws with a readable reason otherwise. */
function validCleanSigninUrl(raw) {
  const s = String(raw || '').trim();
  if (!s) throw new Error('clean_signin needs a url');
  if (s.length > 2048) throw new Error('clean_signin url is too long');
  let u;
  try {
    u = new URL(s);
  } catch (_e) {
    throw new Error('clean_signin url is not a valid URL');
  }
  if (u.protocol !== 'https:' && u.protocol !== 'http:') {
    throw new Error('clean_signin url must be http(s)');
  }
  if (u.username || u.password) throw new Error('clean_signin url must not carry credentials');
  return u.toString();
}

function cleanSigninMinutes(raw) {
  const n = Number(raw);
  if (!Number.isFinite(n) || n <= 0) return CLEAN_SIGNIN_DEFAULT_MINS;
  return Math.min(CLEAN_SIGNIN_MAX_MINS, Math.max(1, Math.round(n)));
}

/** argv for the clean window: the SAME profile and nothing else that marks
 *  the browser as automated. No --remote-debugging-*, no --enable-automation,
 *  no --no-startup-window, no background-throttling switches: just Chrome. */
function cleanSigninArgs(profileDir, url) {
  return [
    `--user-data-dir=${profileDir}`,
    '--no-first-run',
    '--no-default-browser-check',
    '--new-window',
    url
  ];
}

function detectChromePath(explicit, opts) {
  if (explicit && fs.existsSync(explicit)) return explicit;
  const allowEdge = !!(opts && opts.allowEdge);
  const platform = process.platform;
  let candidates = [];
  if (platform === 'darwin') {
    candidates = [
      '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
      '/Applications/Google Chrome Beta.app/Contents/MacOS/Google Chrome Beta',
      '/Applications/Chromium.app/Contents/MacOS/Chromium'
    ];
  } else if (platform === 'win32') {
    const pf = process.env['PROGRAMFILES'] || 'C:\\Program Files';
    const pf86 = process.env['PROGRAMFILES(X86)'] || 'C:\\Program Files (x86)';
    const local = process.env['LOCALAPPDATA'] || path.join(os.homedir(), 'AppData', 'Local');
    candidates = [
      path.join(pf, 'Google', 'Chrome', 'Application', 'chrome.exe'),
      path.join(pf86, 'Google', 'Chrome', 'Application', 'chrome.exe'),
      path.join(local, 'Google', 'Chrome', 'Application', 'chrome.exe')
    ];
    if (allowEdge) {
      // Last resort, only when asked for: Edge is Chromium and speaks the
      // same CDP, and it is on EVERY Windows machine. The bridge runs in its
      // own dedicated profile either way, so nothing of the person's own
      // browser is involved — this just means a machine where the Chrome
      // install failed still gets a working bridge instead of nothing.
      candidates.push(
        path.join(pf86, 'Microsoft', 'Edge', 'Application', 'msedge.exe'),
        path.join(pf, 'Microsoft', 'Edge', 'Application', 'msedge.exe')
      );
    }
  } else {
    candidates = [
      '/usr/bin/google-chrome',
      '/usr/bin/google-chrome-stable',
      '/usr/bin/chromium',
      '/usr/bin/chromium-browser'
    ];
  }
  for (const c of candidates) {
    try {
      if (fs.existsSync(c)) return c;
    } catch (_e) {
      /* ignore */
    }
  }
  return null;
}

function detectCloudflaredPath(explicit) {
  if (explicit && fs.existsSync(explicit)) return explicit;
  const platform = process.platform;
  const names = platform === 'win32' ? ['cloudflared.exe'] : ['cloudflared'];
  // Bundled binary first (shipped inside the app — no brew/choco needed).
  const bundled = [
    path.join(__dirname, 'vendor', names[0]),
    process.resourcesPath ? path.join(process.resourcesPath, 'bin', names[0]) : null
  ];
  for (const b of bundled) {
    try {
      if (b && fs.existsSync(b)) return b;
    } catch (_e) {
      /* ignore */
    }
  }
  const dirs = (process.env.PATH || '').split(path.delimiter);
  if (platform === 'darwin') {
    dirs.push('/opt/homebrew/bin', '/usr/local/bin');
  }
  for (const d of dirs) {
    for (const n of names) {
      const p = path.join(d, n);
      try {
        if (fs.existsSync(p)) return p;
      } catch (_e) {
        /* ignore */
      }
    }
  }
  return null;
}

class Bridge extends EventEmitter {
  constructor() {
    super();
    this.chromeProc = null;
    this.tunnelProc = null;
    this.tunnelUrl = null;
    this.heartbeatTimer = null;
    this.activityTimer = null;
    this.inUse = false; // Neo is actively driving a page right now
    this.running = false; // desired state (user asked bridge ON)
    this.registered = false; // last heartbeat got a 200
    this.lastError = null;
    // A heartbeat that can't reach the server is a DIFFERENT fact from a
    // bridge that won't come up, and it must not overwrite it. Both were
    // one field until recently, so a months-old 'Heartbeat HTTP 502' sat
    // on the device row describing a bridge whose actual problem was its
    // tunnel — and the first diagnosis made from it was wrong.
    this.beatError = null;
    this._restarting = false;
    // Last few lines cloudflared printed. When the tunnel fails, the REASON
    // is in this output and nowhere else: the server used to get only the
    // generic 'cloudflared exited before a tunnel URL appeared', which says
    // that it broke and not one word about why, so
    // diagnosing it meant walking to the machine to read a log window.
    // The tail rides the heartbeat now.
    this._tunnelTail = [];
    // Set by main.js: read the updater's state for the beat, and install when
    // the server's reply says a person asked for it. Kept as injected hooks
    // so the bridge stays runnable (and testable) without the updater.
    this._updateState = null;
    this._onUpdateCommand = null;
    // Same shape for the iMessage relay: an injected getter, so the bridge
    // neither imports nor owns the relay and stays runnable without it.
    this._imessageState = null;
    // And for the setup self-check (setup_check.js): macOS grants, login
    // item, old copies. Injected by main.js; null in a bare bridge.
    this._setupState = null;
    this._updateCommandFor = null;
    this._tunnelBackoffMs = 0;
    this._tunnelRetryTimer = null;
    // Wall-clock due time of the pending retry (0 = none). Reported in the
    // heartbeat so the server can tell "waiting out a backoff" from "stuck".
    this._tunnelRetryAt = 0;
    // True while _ensureTunnel is between "started" and "settled", so the
    // heartbeat backstop can't stack a second launch on a slow first one.
    this._tunnelLaunching = false;
    // When the last tunnel came up (0 = none). A death measured against this
    // separates "the wifi dropped an hour in" (recover instantly) from "the
    // edge connection never worked" (back off, switch protocol).
    this._tunnelUpAt = 0;
    this._shortTunnelDeaths = 0;
    this._forceHttp2 = false;
    // The sealed CDP path (see the header): Chrome's pipe, the multiplexer on
    // it, and the authenticated gate in front. The token is memory-only and
    // is never logged; it leaves this process only inside the heartbeat.
    this.mux = null;
    this.gate = null;
    this.gatePort = 0;
    this._gateToken = null;
    // A launch that exits 0 this fast handed off to another Chrome already
    // holding the Neo profile (an older app's port-mode Chrome, or a plain
    // window): that owner is cleared, never adopted.
    this._handoffMs = 5000;
    this._ownerClearMs = 1500;
    this._cdpWaitMs = 20000;
    this._activityPollMs = 3000;
    // Browser self-heal (see CHROME_HEALTHY_MS above). Tunables are fields so
    // a test can walk the whole ladder in milliseconds.
    this._chromeFails = 0;
    this._chromeUpAt = 0;
    this._healthyTimer = null;
    this._healthyMs = CHROME_HEALTHY_MS;
    this._restartBackoffMs = 0;
    this._restartFirstMs = RESTART_BACKOFF_FIRST_MS;
    this._restartCapMs = RESTART_BACKOFF_CAP_MS;
    this._restartTimer = null;
    this._restartAt = 0;
    this._clearLocksAt = 3;
    this._dropCrashStateAt = 5;
    this._freshProfileAt = 7;
    this._stepsDone = new Set();
    // What the dashboard shows: null when healthy, else
    // { state: 'recovering' | 'down', failures, step, steps, reason, at }.
    this.recovery = null;
    // The last remote command this app ran ({id, cmd, ok, error, at}), echoed
    // on the beat so the server can say "restart_browser ran at 10:31".
    this.lastCommand = null;
    try {
      // A relaunch_app result is written before the old process exits and
      // reported by the new one (the old one's last beat is already gone).
      const prev = config.load().lastRemoteCommand;
      if (prev && typeof prev === 'object') this.lastCommand = prev;
    } catch (_e) { /* no config yet */ }
    this._commandsSeen = new Set(this.lastCommand && this.lastCommand.id ? [this.lastCommand.id] : []);
    // Injected by main.js: a full app relaunch (relaunch_app).
    this._onRelaunchApp = null;
    // CLEAN SIGN-IN (0.9.3): null, or the open session
    // { url, since, endsAt, wasRunning, proc, timer, id, ending }.
    this._cleanSignin = null;
    // A clean window that exits faster than this never really opened.
    this._cleanSettleMs = 3000;
    // One "minute" of the sign-in timeout; a test shrinks it.
    this._cleanMinuteMs = 60000;
    // Injectable so a test can stand in for Chrome.
    this._spawnClean = (chromePath, args) => spawn(chromePath, args, {
      stdio: 'ignore',
      cwd: NEUTRAL_CWD
    });
    // OWN BROWSER (0.9.4; see own_browser.js). Which browser the
    // bridge runs and why: {kind, version, ownIdentity, keychain, migration,
    // error}. Rides the beat so Neo can tell a Mac still on the shared Google
    // Chrome from one on its own Chrome for Testing.
    this.browser = null;
    // Injectable for tests: the person's Google Chrome (used ONLY to read the
    // old profile's cookies once), the Keychain probe, and the own-browser
    // installer's deps (download/extract/index fetch).
    this._legacyChromePath = (cfg, opts) => detectChromePath(cfg && cfg.chromePath, opts);
    this._keychainProbe = () => ownBrowser.foreignKeychainItem();
    this._ownBrowserDeps = {};
    this._exportFailsBeforeGivingUp = 3;
    // CDP RELAY (0.9.0): the reverse WebSocket to Neo (see the header).
    this.relay = null;
    this._relayConnecting = false;
    this._relayRetryTimer = null;
    this._relayRetryAt = 0;
    this._relayBackoffMs = 0;
    // Set when the server answered the relay upgrade with 404 (an older
    // server): this bridge run uses the tunnel instead.
    this._relayUnsupported = false;
    this.relayError = null;
  }

  /** Which transport this bridge run uses right now. */
  _transport(cfg) {
    if (this._relayUnsupported) return 'tunnel';
    return cdpTransport(cfg || config.load());
  }

  _relayAlive() {
    return !!this.relay && this.relay.alive();
  }

  /** Remember cloudflared's own words (bounded), so a failure can explain
   *  itself. Never contains the secret — this is the tunnel's stdio only. */
  _noteTunnelOutput(text) {
    for (const line of String(text).split(/\r?\n/)) {
      const t = line.trim();
      if (!t) continue;
      this._tunnelTail.push(t.slice(0, 200));
    }
    while (this._tunnelTail.length > 8) this._tunnelTail.shift();
  }

  _tunnelTailText() {
    return this._tunnelTail.join(' | ').slice(0, 600);
  }

  status() {
    return {
      running: this.running,
      chromeUp: !!this.chromeProc && !!this.mux,
      // Always true from 0.8.0: the browser is reachable only with the token.
      sealed: true,
      tunnelUrl: this.tunnelUrl,
      transport: this._relayUnsupported ? 'tunnel' : cdpTransport(this._cfgCache || {}),
      relayUp: this._relayAlive(),
      registered: this.registered,
      online: this.running && (!!this.tunnelUrl || this._relayAlive()) && this.registered,
      inUse: this.inUse,
      // The bridge's own fault wins: it is the one a person can act on.
      lastError: this.lastError || this.beatError,
      bridgeError: this.lastError,
      beatError: this.beatError,
      tunnelLog: this._tunnelTail.slice(),
      recovery: this._recoveryView(),
      cleanSignin: this._cleanSigninView(),
      browser: this._browserView()
    };
  }

  /** Open a visible window of the bridge Chrome, showing the explainer page
   *  (from the tray, so the user can inspect the profile or log into sites).
   *  While the bridge runs, the window is opened THROUGH the pipe: a second
   *  Chrome launch would only hand off to the running one, and a debug flag on
   *  it would be a way around the gate. With the bridge off, a plain window
   *  (no port, no pipe) is safe: nothing can drive it, and the next bridge
   *  start replaces it. */
  openWindow() {
    const cfg = config.load();
    const base = require('./server').base(cfg);
    if (!base) return;
    const url = base + '/static/desktop/bridge.html';
    if (this.mux && !this.mux.closed) {
      this.mux.call('Target.createTarget', { url, newWindow: true }, 10000)
        .catch((e) => this._log('Could not open a bridge window: ' + (e && e.message ? e.message : e)));
      return;
    }
    if (this.running) {
      // Chrome is coming up right now; open the window once it can.
      this.once('chrome-ready', () => this.openWindow());
      return;
    }
    const pick = this._plainBrowser(cfg);
    if (!pick) return;
    spawn(pick.path, [
      `--user-data-dir=${config.CHROME_PROFILE_DIR}`,
      ...pick.args,
      '--new-window',
      url
    ], { stdio: 'ignore', detached: true, cwd: NEUTRAL_CWD }).unref();
  }

  /** The browser for a PLAIN window on the bridge profile (no pipe): the
   *  tray's "open" with the bridge off, and the clean sign-in window. Once the
   *  profile belongs to the own browser it is ONLY ever opened by that
   *  browser — Google Chrome cannot read its cookies, and opening it there is
   *  exactly the shared-identity confusion this release removes. Null when
   *  there is nothing to open it with. */
  _plainBrowser(cfg) {
    if (ownBrowser.wanted(cfg)) {
      const m = ownBrowser.readMarker();
      if (m && m.browser === 'cft') {
        const inst = ownBrowser.newestInstalled();
        if (!inst) return null;
        return { path: inst.path, args: m.keychain === 'mock' ? ['--use-mock-keychain'] : [], own: true };
      }
    }
    const p = this._legacyChromePath(cfg) || this._legacyChromePath(cfg, { allowEdge: true });
    return p ? { path: p, args: [], own: false } : null;
  }

  _browserView() {
    const b = this.browser;
    if (!b) return null;
    const out = { kind: b.kind, ownIdentity: !!b.ownIdentity };
    if (b.version) out.version = String(b.version).slice(0, 32);
    if (b.keychain) out.keychain = b.keychain;
    if (b.migration) out.migration = b.migration;
    if (b.error) out.error = String(b.error).slice(0, 300);
    return out;
  }

  /** The bridge Chrome's page targets, asked over the pipe. [] when it is not
   *  up. Used by the activity watch and by the updater's hold check. */
  async pageTargets() {
    const mux = this.mux;
    if (!mux || mux.closed) return [];
    const r = await mux.call('Target.getTargets', {}, 3000);
    return (r.targetInfos || [])
      .filter((t) => t.type === 'page')
      .map((t) => ({ id: t.targetId, type: t.type, url: t.url, title: t.title }));
  }

  /** Poll the bridge Chrome's target list (an in-process client of the
   *  multiplexer, never a network call): any real page (not the explainer,
   *  not blank/chrome:// chrome) means Neo's server is driving the browser —
   *  surface it (tray turns blue: "Neo is using your browser"). */
  _startActivityWatch(_cfg) {
    this._stopActivityWatch();
    const check = () => {
      if (!this.mux || this.mux.closed) return;
      this.pageTargets().then((pages) => {
        const inUse = pages.some((t) => {
          const u = String(t.url || '');
          return u && !u.startsWith('about:') && !u.startsWith('chrome') &&
            !u.includes('/static/desktop/bridge.html');
        });
        if (inUse !== this.inUse) {
          this.inUse = inUse;
          this._log(inUse ? 'Neo is driving the browser.' : 'Browser idle again.');
          this._emitStatus();
        }
      }).catch(() => { /* a slow answer is not a dead browser; exit says that */ });
    };
    this.activityTimer = setInterval(check, this._activityPollMs);
    this._startPageReaper(_cfg);
  }

  /** Close idle automation pages (page_reaper.js). Off with
   *  config pageReaper:false; pageReaperIdleMinutes / pageReaperMaxIdle tune. */
  _startPageReaper(cfg) {
    this._stopPageReaper();
    const c = cfg || {};
    if (c.pageReaper === false || !this.mux) return;
    this.pageReaper = new PageReaper({
      mux: this.mux,
      idleMs: (Number(c.pageReaperIdleMinutes) > 0 ? Number(c.pageReaperIdleMinutes) : 30) * 60000,
      maxIdle: Number(c.pageReaperMaxIdle) > 0 ? Number(c.pageReaperMaxIdle) : 8,
      // The heartbeat's neo_targets (0.9.2): null until a server
      // that sends them answers; the reaper treats null/stale as "unknown".
      owned: () => this._neoTargets,
      log: (l) => this._log(l)
    });
    this.pageReaper.start();
  }

  _stopPageReaper() {
    if (this.pageReaper) this.pageReaper.stop();
    this.pageReaper = null;
  }

  _stopActivityWatch() {
    this._stopPageReaper();
    if (this.activityTimer) {
      clearInterval(this.activityTimer);
      this.activityTimer = null;
    }
    this.inUse = false;
  }

  _emitStatus() {
    this.emit('status', this.status());
  }

  _log(line) {
    // NEVER include the secret. Callers pass only safe strings.
    this.emit('log', line);
  }

  async start() {
    if (this.running) return;
    if (this._cleanSignin) {
      // A person is signing in, in this profile, with no automation attached.
      // Starting the piped Chrome now would hand off to (or kill) that window.
      // The session brings the bridge back itself when it closes.
      if (!this._cleanSignin.ending) this._cleanSignin.wasRunning = true;
      this._log('A clean sign-in window is open; the bridge starts when it closes.');
      return;
    }
    const cfg = config.load();
    if (!cfg.secret) {
      this.lastError = 'No secret set — open Settings and paste ECHO_DESKTOP_SECRET.';
      this._log(this.lastError);
      this._emitStatus();
      throw new Error(this.lastError);
    }
    this.running = true;
    this.lastError = null;
    this._emitStatus();
    try {
      await this._bringUp(cfg);
    } catch (e) {
      this.lastError = String(e && e.message ? e.message : e);
      this._log('Bridge start failed: ' + this.lastError);
      if (this.running && this._isChromeLaunchFailure(e)) {
        // The bridge used to stop() here, so an app LAUNCHED onto a broken
        // Chrome sat with the bridge off until a person clicked Start, which
        // is the 17-hour outage from the other direction. The person asked
        // for the bridge on; keep it on and recover on the ladder.
        this._noteChromeFailure(this.lastError);
        this._scheduleRestart('start-failed');
        throw e;
      }
      this._emitStatus();
      await this.stop();
      throw e;
    }
  }

  /** A failure of Chrome itself (crash, abort, no pipe answer) as opposed to
   *  a setup problem no retry can fix (no secret). Chrome missing is retried
   *  too: the person may install it, and ensureChrome may land it. */
  _isChromeLaunchFailure(e) {
    const m = String(e && e.message ? e.message : e);
    return /Chrome|pipe/i.test(m) && !/No secret set/.test(m);
  }

  async _bringUp(cfg) {
    // Chrome is the thing the bridge IS; the tunnel is how the server
    // reaches it. Only the first is allowed to fail the bring-up.
    await this._launchChrome(cfg);
    this._startHeartbeat(cfg);
    this._startActivityWatch(cfg);
    this._emitStatus();
    // NEVER throws: a tunnel that won't come up now retries on a backoff for
    // as long as the user wants the bridge on. Before this, one failed
    // launch rejected all the way out of start(), whose catch called stop()
    // — so a healthy Chrome was killed and the bridge stayed down until a
    // human clicked Start again, which nobody can do while away from the machine.
    await this._ensureTransport(cfg);
  }

  /** Bring up whichever transport this run uses. Never throws. */
  async _ensureTransport(cfg) {
    this._cfgCache = { cdpTransport: cfg && cfg.cdpTransport };
    if (this._transport(cfg) === 'relay') return this._ensureRelay(cfg);
    return this._ensureTunnel(cfg);
  }

  /** Connect the reverse WebSocket to Neo; on failure, retry on a backoff
   *  (2s doubling to 60s, forever). A 404 means the server has no relay:
   *  fall back to the quick tunnel for this run. */
  async _ensureRelay(cfg) {
    if (!this.running || this._relayConnecting || this._relayAlive()) return;
    if (!this.gatePort || !this._gateToken) return; // Chrome not up; _bringUp calls again
    this._clearRelayRetry();
    this._relayConnecting = true;
    const url = relayUrl(require('./server').base(cfg));
    try {
      const rc = new RelayClient({
        url,
        deviceSecret: cfg.secret,
        cdpToken: this._gateToken,
        gatePort: this.gatePort
      });
      rc.on('log', (l) => this._log(l));
      await rc.connect();
      if (!this.running) { rc.close(); return; }
      this.relay = rc;
      this._relayBackoffMs = 0;
      this.relayError = null;
      this.lastError = null;
      this._log('CDP relay connected to Neo (no tunnel needed).');
      rc.on('close', () => {
        if (this.relay !== rc) return;
        this.relay = null;
        this.registered = false;
        this._emitStatus();
        if (this.running) {
          this._log('CDP relay dropped; reconnecting…');
          this._scheduleRelayRetry();
        }
      });
      this._emitStatus();
      // Publish the endpoint now rather than at the next beat.
      this._heartbeatOnce(config.load()).catch(() => {});
    } catch (e) {
      const why = String(e && e.message ? e.message : e);
      if (e && e.status === 404) {
        this._relayUnsupported = true;
        this._log('This Neo server has no CDP relay (404); using the quick tunnel instead.');
        this._relayConnecting = false;
        return this._ensureTunnel(cfg);
      }
      this.relayError = 'CDP relay: ' + why;
      this.lastError = this.relayError;
      this._log(this.relayError);
      this._emitStatus();
      this._scheduleRelayRetry();
    } finally {
      this._relayConnecting = false;
    }
  }

  _scheduleRelayRetry() {
    if (!this.running || this._relayRetryTimer) return;
    this._relayBackoffMs = this._relayBackoffMs
      ? Math.min(this._relayBackoffMs * 2, RELAY_BACKOFF_CAP_MS)
      : RELAY_BACKOFF_FIRST_MS;
    const delay = this._relayBackoffMs;
    this._relayRetryAt = Date.now() + delay;
    this._relayRetryTimer = setTimeout(() => {
      this._relayRetryTimer = null;
      this._relayRetryAt = 0;
      if (!this.running) return;
      this._ensureRelay(config.load()).catch(() => {});
    }, delay);
    if (this._relayRetryTimer.unref) this._relayRetryTimer.unref();
  }

  _clearRelayRetry() {
    if (this._relayRetryTimer) {
      clearTimeout(this._relayRetryTimer);
      this._relayRetryTimer = null;
    }
    this._relayRetryAt = 0;
  }

  _closeRelay() {
    this._clearRelayRetry();
    const rc = this.relay;
    this.relay = null;
    if (rc) {
      try { rc.close(); } catch (_e) { /* ignore */ }
    }
  }

  /** Bring the tunnel up, and if it won't come up, keep trying. */
  async _ensureTunnel(cfg) {
    if (!this.running || this._tunnelLaunching) return;
    this._clearTunnelRetry();
    this._tunnelLaunching = true;
    try {
      await this._launchTunnel(cfg);
      this._tunnelBackoffMs = 0;
      this.lastError = null;
    } catch (e) {
      const why = String(e && e.message ? e.message : e);
      const tail = this._tunnelTailText();
      this.lastError = tail ? why + ' — ' + tail : why;
      this._log('Tunnel failed: ' + this.lastError);
      if (/exited before a tunnel URL/.test(why) && !tail) {
        this._log(
          'cloudflared said nothing before exiting. An out-of-date build is ' +
            'the usual cause (Cloudflare turns off quick tunnels for old ' +
            'clients); the bundled one updates with the app.'
        );
      }
      this._emitStatus();
      this._scheduleTunnelRetry(/status 429/.test(this.lastError || ''));
    } finally {
      this._tunnelLaunching = false;
    }
  }

  _scheduleTunnelRetry(rateLimited = false) {
    if (!this.running || this._tunnelRetryTimer) return;
    if (rateLimited) {
      // Cloudflare answered 429: this IP is over the quick-tunnel creation
      // limit, and every retry is itself a new creation request. The
      // 2-minute ladder below therefore keeps the throttle hot forever —
      // a device can sit in that loop for hours while a one-off request
      // from another IP succeeds in seconds.
      // Back off long enough for the rate-limit window to actually clear.
      this._tunnelBackoffMs = Math.min(
        Math.max(this._tunnelBackoffMs * 2, 15 * 60000),
        60 * 60000
      );
    } else {
      // 5s, 10s, 20s, 40s, 80s, then every 2 minutes, forever. Cheap enough
      // to run all day, and it means a tunnel outage heals itself the moment
      // Cloudflare (or the network, or the laptop's wifi) comes back.
      this._tunnelBackoffMs = this._tunnelBackoffMs
        ? Math.min(this._tunnelBackoffMs * 2, 120000)
        : 5000;
    }
    const delay = this._tunnelBackoffMs;
    this._log(`Retrying the tunnel in ${Math.round(delay / 1000)}s…`);
    this._tunnelRetryAt = Date.now() + delay;
    this._tunnelRetryTimer = setTimeout(() => {
      this._tunnelRetryTimer = null;
      this._tunnelRetryAt = 0;
      if (!this.running) return;
      try {
        this._ensureTunnel(config.load()).catch(() => {});
      } catch (e) {
        // A throw here used to kill the retry chain silently — the bridge
        // then sat "running" with no tunnel and nothing pending forever
        // (the heartbeat backstop also covers this, belt and braces).
        this._log('Tunnel retry failed to start: ' + (e && e.message ? e.message : e));
        this._scheduleTunnelRetry(false);
      }
    }, delay);
  }

  _clearTunnelRetry() {
    if (this._tunnelRetryTimer) {
      clearTimeout(this._tunnelRetryTimer);
      this._tunnelRetryTimer = null;
    }
    this._tunnelRetryAt = 0;
  }

  /** A tunnel that dies (or goes stale after a nap) takes only itself down.
   *  Restarting Chrome for it would close windows out from under whatever
   *  the person was doing, to fix something Chrome had no part in. */
  _recoverTunnel(reason) {
    if (!this.running) return;
    const lifeMs = this._tunnelUpAt ? Date.now() - this._tunnelUpAt : Infinity;
    this._tunnelUpAt = 0;
    if (this.tunnelProc) {
      // Deliberate replacement: the old process's own 'close' must not
      // trigger a SECOND recovery against the tunnel that replaces it.
      try { this.tunnelProc.__echoReplaced = true; this.tunnelProc.kill(); } catch (_e) { /* ignore */ }
      this.tunnelProc = null;
    }
    this.tunnelUrl = null;
    this.registered = false;
    if (reason === 'tunnel-exit' && lifeMs < SHORT_TUNNEL_LIFE_MS) {
      // A tunnel that died this soon after minting a URL did not lose the
      // network — the URL comes from an HTTPS call that worked. What failed
      // is the data-plane connection to Cloudflare's edge (QUIC/UDP blocked
      // is the classic cause, common on VM NAT). Two consequences, both
      // learned on a Windows VM: retry over http2, whose
      // TCP transport survives networks that eat UDP, and NEVER retry
      // instantly — every recovery is a fresh quick-tunnel creation, and
      // the instant loop re-tripped the per-IP 429 the moment it cleared.
      this._shortTunnelDeaths += 1;
      const tail = this._tunnelTailText();
      this.lastError =
        `tunnel died ${Math.round(lifeMs / 1000)}s after coming up` +
        (tail ? ' — ' + tail : '');
      if (!this._forceHttp2) {
        this._forceHttp2 = true;
        this._log(
          'Tunnel died right after coming up — switching to --protocol ' +
            'http2 for the next attempt (QUIC is likely blocked here).'
        );
      }
      this._log(`Recovering the tunnel on a backoff (reason: ${reason})…`);
      this._emitStatus();
      // One quick retry so the http2 switch gets its chance; if that dies
      // short too, treat it like a rate-limit and wait the window out.
      this._scheduleTunnelRetry(this._shortTunnelDeaths >= 2);
      return;
    }
    this._shortTunnelDeaths = 0;
    this._log(`Recovering the tunnel (reason: ${reason})…`);
    this._emitStatus();
    this._ensureTunnel(config.load()).catch(() => {});
  }

  /** Another Chrome owns the Neo profile (an older app's port-mode Chrome,
   *  or a plain window): every launch we make hands off to it and exits, and
   *  this app holds no pipe to it. It is never adopted. Close it so our own
   *  piped Chrome can take its place. Matches ONLY processes whose command
   *  line names this OS user's dedicated profile dir: never the user's
   *  everyday Chrome, never another user's bridge. */
  _clearProfileOwner() {
    this._log(
      'Another Chrome owns the Neo profile and this app has no pipe to it — ' +
        'closing it so a sealed one can take its place.'
    );
    try {
      if (process.platform === 'win32') {
        // No pkill on Windows: match the profile dir in the process command
        // line via CIM, exactly as narrow as pkill -f. Only chrome.exe whose
        // argv names the dedicated Neo profile dies — never the user's
        // everyday Chrome.
        const needle = config.CHROME_PROFILE_DIR.replace(/'/g, "''");
        const ps =
          "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | " +
          `Where-Object { $_.CommandLine -like '*${needle}*' } | ` +
          'ForEach-Object { Stop-Process -Id $_.ProcessId -Force }';
        spawn('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', ps], {
          stdio: 'ignore',
          windowsHide: true
        });
      } else {
        spawn('pkill', ['-f', config.CHROME_PROFILE_DIR], { stdio: 'ignore' });
      }
    } catch (_e) {
      /* ignore */
    }
  }

  async _launchChrome(cfg) {
    // macOS: the bridge runs its OWN browser (Chrome for Testing), a different
    // app from the person's Google Chrome. Null = not on this platform/config,
    // or it could not be had yet: the shared Google Chrome, as before.
    const own = ownBrowser.wanted(cfg) ? await this._prepareOwnBrowser(cfg) : null;
    // A machine with no Chrome is not a user error to report, it's a missing
    // dependency to fetch: on Windows we install Google's own package
    // per-user (no admin prompt) and carry on. Never throws.
    if (!own && !this._legacyChromePath(cfg)) {
      await ensureChrome({
        detect: () => this._legacyChromePath(cfg),
        log: (line) => this._log(line),
        allow: cfg.autoInstallChrome !== false
      });
    }
    try {
      await this._spawnChrome(cfg, own);
    } catch (e) {
      if (!e || !e.handedOff || !this.running) throw e;
      // The profile is held by a Chrome we did not spawn. Clear it once and
      // launch again; a second hand-off is a real failure.
      this._clearProfileOwner();
      await new Promise((r) => setTimeout(r, this._ownerClearMs));
      if (!this.running) throw e;
      await this._spawnChrome(cfg, own);
    }
    if (own && own.importCookies) await this._importCookies(own);
  }

  /** Get the own browser ready to launch: installed, and the profile keyed to
   *  it (migrating a Google-Chrome profile once). Returns
   *  {path, version, args, keychain, importCookies?, migration?}, or null to
   *  run the shared Google Chrome this time (reason in this.browser.error).
   *  Throws only when the profile ALREADY belongs to the own browser and that
   *  browser cannot be had: Google Chrome cannot read that profile, so
   *  "falling back" there would silently sign the bridge out of everything. */
  async _prepareOwnBrowser(cfg) {
    const profile = config.CHROME_PROFILE_DIR;
    const marker = ownBrowser.readMarker();
    const migrated = !!(marker && marker.browser === 'cft');
    const inst = await ownBrowser.ensure(Object.assign({
      log: (line) => this._log(line),
      allow: cfg.autoInstallChrome !== false
    }, this._ownBrowserDeps));
    if (!inst) {
      const why = ownBrowser.readState().lastError || 'not installed';
      if (migrated) {
        this.browser = { kind: 'cft', ownIdentity: true, keychain: marker.keychain,
          error: `own browser missing: ${why}` };
        throw new Error(`Neo's own browser (Chrome for Testing) is missing and could not be installed: ${why}`);
      }
      this.browser = { kind: 'chrome', ownIdentity: false,
        error: `own browser not installed yet (${why}); using Google Chrome` };
      return null;
    }
    const pick = { path: inst.path, version: inst.version, args: [] };
    if (migrated) {
      pick.keychain = marker.keychain === 'mock' ? 'mock' : 'real';
      if (pick.keychain === 'mock') pick.args.push('--use-mock-keychain');
      this.browser = { kind: 'cft', version: inst.version, path: inst.path, ownIdentity: true, keychain: pick.keychain };
      return pick;
    }
    // Not migrated yet. A Chrome refuses a profile written by a NEWER major,
    // so wait for a CfT at least as new as the Google Chrome that wrote it.
    const pv = ownBrowser.profileVersion(profile);
    if (pv && ownBrowser.major(pv) > ownBrowser.major(inst.version)) {
      this.browser = { kind: 'chrome', ownIdentity: false,
        error: `own browser ${inst.version} is older than the profile (${pv}); waiting for a newer one` };
      ownBrowser.writeState({ lastCheckAt: 0 });
      return null;
    }
    return this._migrateToOwnBrowser(cfg, pick);
  }

  /** ONE-TIME: re-key the bridge profile from Google Chrome to the own
   *  browser without losing a single sign-in (see own_browser.js, "THE
   *  COOKIE KEY"). Google Chrome reads its own cookies out over its pipe,
   *  decrypted — no Keychain prompt, no password. Its cookie DBs are then
   *  moved to a backup (crash-safe: migration.json points at it and the next
   *  launch restores it before trying again), and the own browser imports
   *  them over CDP once it is up (_importCookies writes the marker). Site
   *  storage (localStorage, IndexedDB) is not encrypted and stays in place. */
  async _migrateToOwnBrowser(cfg, pick) {
    const profile = config.CHROME_PROFILE_DIR;
    const migPath = path.join(ownBrowser.root(), 'migration.json');
    let mig = null;
    try { mig = JSON.parse(fs.readFileSync(migPath, 'utf8')); } catch (_e) { /* none */ }
    if (mig && mig.backupDir) {
      // An earlier attempt stopped between moving the cookies aside and
      // importing them. Put Google Chrome's cookie DBs back and start over.
      this._restoreCookieBackup(mig.backupDir);
      try { fs.unlinkSync(migPath); } catch (_e) { /* ignore */ }
    }
    const keychain = this._keychainProbe() ? 'mock' : 'real';
    pick.keychain = keychain;
    if (keychain === 'mock') pick.args.push('--use-mock-keychain');
    if (!ownBrowser.hasCookies(profile)) {
      ownBrowser.writeMarker({ browser: 'cft', keychain, migratedAt: Date.now(), from: 'empty', cookies: 0 });
      this._log("The bridge now runs Neo's own browser (Chrome for Testing); there were no sign-ins to carry over.");
      this.browser = { kind: 'cft', version: pick.version, path: pick.path, ownIdentity: true, keychain,
        migration: { cookies: 0 } };
      return pick;
    }
    const st = ownBrowser.readState();
    const fails = st.exportFails || 0;
    const legacy = this._legacyChromePath(cfg);
    let cookies = null;
    let lost = null;
    if (!legacy) {
      lost = 'Google Chrome is not installed, so its saved sign-ins cannot be read';
    } else {
      try {
        cookies = await this._exportCookies(legacy);
      } catch (e) {
        const msg = String(e && e.message ? e.message : e);
        ownBrowser.writeState({ exportFails: fails + 1, lastExportError: msg });
        if (fails + 1 < this._exportFailsBeforeGivingUp) {
          // Keep every sign-in: stay on Google Chrome this run, try again on
          // the next launch. Reported on the beat.
          this.browser = { kind: 'chrome', ownIdentity: false,
            error: `could not read the old browser's sign-ins (${msg}); retrying next launch` };
          return null;
        }
        lost = `could not read the old browser's sign-ins after ${fails + 1} tries: ${msg}`;
      }
    }
    const backupDir = path.join(ownBrowser.root(), `chrome-cookies-${stamp()}`);
    const moved = [];
    for (const f of ownBrowser.cookieFiles(profile)) {
      if (!fs.existsSync(f)) continue;
      const rel = path.relative(profile, f);
      const to = path.join(backupDir, rel);
      fs.mkdirSync(path.dirname(to), { recursive: true });
      fs.copyFileSync(f, to);
      moved.push(rel);
    }
    fs.mkdirSync(ownBrowser.root(), { recursive: true });
    fs.writeFileSync(migPath, JSON.stringify({ backupDir, files: moved, at: Date.now() }));
    for (const rel of moved) {
      try { fs.unlinkSync(path.join(profile, rel)); } catch (_e) { /* ignore */ }
    }
    pick.importCookies = cookies || [];
    pick.migration = { backupDir, exported: cookies ? cookies.length : 0, lost };
    if (lost) this._log(`Moving to Neo's own browser WITHOUT the old sign-ins: ${lost}. ` +
      `Google Chrome's cookie store is kept at ${backupDir}.`);
    else this._log(`Moving the bridge to Neo's own browser; carrying over ${cookies.length} sign-in cookies.`);
    return pick;
  }

  _restoreCookieBackup(backupDir) {
    const profile = config.CHROME_PROFILE_DIR;
    for (const f of ownBrowser.cookieFiles(profile)) {
      const rel = path.relative(profile, f);
      const src = path.join(backupDir, rel);
      try {
        if (fs.existsSync(src)) {
          fs.mkdirSync(path.dirname(f), { recursive: true });
          fs.copyFileSync(src, f);
        } else {
          // Whatever the own browser wrote there is keyed to it, not Chrome.
          fs.rmSync(f, { force: true });
        }
      } catch (_e) { /* ignore */ }
    }
    this._log('Restored the old browser\'s cookie store from an interrupted move; trying again.');
  }

  /** Read every cookie out of the profile through Google Chrome's own pipe,
   *  then close it. Windowless and seconds long. */
  async _exportCookies(chromePath) {
    const profile = config.CHROME_PROFILE_DIR;
    await this._killProfileChrome();
    const proc = spawn(chromePath, [
      '--remote-debugging-pipe',
      `--user-data-dir=${profile}`,
      '--no-first-run',
      '--no-default-browser-check',
      '--no-startup-window'
    ], { stdio: ['ignore', 'ignore', 'ignore', 'pipe', 'pipe'], cwd: NEUTRAL_CWD });
    const exited = new Promise((resolve) => {
      proc.on('exit', () => resolve());
      proc.on('error', () => resolve());
    });
    const io = proc.stdio || [];
    if (!io[3] || !io[4]) {
      try { proc.kill('SIGKILL'); } catch (_e) { /* ignore */ }
      throw new Error('Chrome started without its debugging pipe');
    }
    const mux = new Multiplexer(new PipeTransport(io[3], io[4]));
    try {
      await mux.call('Browser.getVersion', {}, this._cdpWaitMs);
      const r = await mux.call('Storage.getCookies', {}, 30000);
      const cookies = (r && Array.isArray(r.cookies)) ? r.cookies : [];
      try { await mux.call('Browser.close', {}, 5000); } catch (_e) { /* exiting */ }
      return cookies;
    } finally {
      let guardTimer = null;
      const guard = new Promise((r) => { guardTimer = setTimeout(r, 10000); });
      await Promise.race([exited, guard]);
      clearTimeout(guardTimer);
      try { if (proc.exitCode === null && proc.signalCode === null) proc.kill('SIGKILL'); } catch (_e) { /* ignore */ }
      try { mux.close(); } catch (_e) { /* ignore */ }
      await this._killProfileChrome();
    }
  }

  /** Second half of the migration, with the own browser up: set the cookies,
   *  then write the marker. A cookie Chrome rejects is counted, not fatal; a
   *  dead pipe is (the next launch restores the backup and starts over). */
  async _importCookies(pick) {
    const params = ownBrowser.toCookieParams(pick.importCookies);
    let ok = 0;
    let failed = 0;
    const mux = this.mux;
    if (!mux || mux.closed) throw new Error('own browser closed before its cookies could be imported');
    for (let i = 0; i < params.length; i += 100) {
      const batch = params.slice(i, i + 100);
      try {
        await mux.call('Storage.setCookies', { cookies: batch }, 30000);
        ok += batch.length;
      } catch (_e) {
        if (mux.closed) throw new Error('own browser closed while importing cookies');
        for (const c of batch) {
          try {
            await mux.call('Storage.setCookies', { cookies: [c] }, 10000);
            ok += 1;
          } catch (_e2) {
            failed += 1;
          }
        }
      }
    }
    const mig = pick.migration || {};
    ownBrowser.writeMarker({
      browser: 'cft', keychain: pick.keychain || 'real', migratedAt: Date.now(),
      from: 'chrome', exported: params.length, imported: ok, failed,
      backupDir: mig.backupDir || null, lost: mig.lost || null
    });
    try { fs.unlinkSync(path.join(ownBrowser.root(), 'migration.json')); } catch (_e) { /* ignore */ }
    ownBrowser.writeState({ exportFails: 0 });
    pick.importCookies = null;
    this.browser = { kind: 'cft', version: pick.version, path: pick.path, ownIdentity: true, keychain: pick.keychain,
      migration: { cookies: ok, failed, lost: mig.lost || undefined } };
    this._log(`The bridge now runs Neo's own browser (Chrome for Testing ${pick.version}); ` +
      `carried over ${ok} cookies${failed ? `, ${failed} rejected` : ''}. Your own Chrome is yours again.`);
    this._emitStatus();
  }

  _spawnChrome(cfg, own) {
    let chromePath = own ? own.path : this._legacyChromePath(cfg);
    if (!own && chromePath) {
      this.browser = { kind: 'chrome', ownIdentity: false,
        error: this.browser && !this.browser.ownIdentity ? this.browser.error : undefined };
    }
    if (!chromePath) {
      // Chrome is absent and we could not install one. Edge is Chromium and
      // is always present on Windows, so the bridge works rather than dies.
      chromePath = this._legacyChromePath(cfg, { allowEdge: true });
      if (chromePath) {
        this._log(
          'Google Chrome is not installed and could not be installed ' +
            'automatically — falling back to Microsoft Edge, which speaks ' +
            'the same protocol. Install Chrome for the supported setup.'
        );
      }
    }
    if (!chromePath) {
      return Promise.reject(new Error(
        'Google Chrome not found. Install Chrome, or set chromePath in ' +
          config.CONFIG_PATH
      ));
    }
    try {
      fs.mkdirSync(config.CHROME_PROFILE_DIR, { recursive: true });
    } catch (_e) {
      /* ignore */
    }
    const args = [
      // NO TCP port. CDP travels over fds 3/4, which only this process holds;
      // the authenticated gate (cdp_gate.js) is the one way in.
      '--remote-debugging-pipe',
      `--user-data-dir=${config.CHROME_PROFILE_DIR}`,
      '--no-first-run',
      '--no-default-browser-check',
      '--disable-features=Translate',
      // NO window at launch: the bridge Chrome is infrastructure, and a
      // window shoved in the user's face on every app open was the #1
      // complaint. With --no-startup-window Chrome runs
      // windowless in the background; a window APPEARS only when Neo's
      // server actually opens a page over CDP (the automation is visible
      // live, which is the honest "in use" indicator) — and the tray flips
      // to "Neo is using your browser" via the activity watcher below.
      '--no-startup-window',
      // The server MINIMIZES automation windows right after opening them
      // (each run stole OS focus). A minimized/occluded window
      // must keep rendering, or the live recording card in the thread would
      // freeze on its first frame — these three keep the compositor and
      // renderer awake while the window is out of sight.
      '--disable-backgrounding-occluded-windows',
      '--disable-renderer-backgrounding',
      '--disable-background-timer-throttling'
    ];
    if (own && own.args) args.push(...own.args);
    this._log(own
      ? `Launching Neo's own browser (Chrome for Testing ${own.version}, dedicated Neo profile, sealed pipe)…`
      : 'Launching Chrome (dedicated Neo profile, sealed pipe)…');
    const spawnedAt = Date.now();
    // cwd matters on WINDOWS and only there. A child inherits our working
    // directory, which for an installed Echo.exe is the install folder
    // itself — and a live process sitting in a directory makes Windows
    // refuse to rename it. That is exactly the rename the update swap does,
    // so a Chrome that outlives us turns every self-update into a rollback
    // (the VM looped 0.6.3 -> 0.6.3 forever). POSIX has no such
    // rule, which is why the Macs never saw it.
    const proc = spawn(chromePath, args, {
      stdio: ['ignore', 'ignore', 'ignore', 'pipe', 'pipe'],
      cwd: NEUTRAL_CWD
    });
    this.chromeProc = proc;
    return new Promise((resolve, reject) => {
      let settled = false;
      let mux = null;
      const fail = (err) => {
        if (settled) return;
        settled = true;
        if (mux) mux.close();
        if (this.chromeProc === proc) {
          try { proc.__echoReplaced = true; proc.kill(); } catch (_e) { /* ignore */ }
          this.chromeProc = null;
        }
        reject(err);
      };
      proc.on('exit', (code, signal) => {
        this._log(`Chrome exited (code=${code} signal=${signal}).`);
        if (this.chromeProc === proc) this.chromeProc = null;
        if (mux) mux.close();
        if (!settled) {
          // Exit 0 within seconds is Chrome's "Opening in existing browser
          // session" hand-off: another Chrome holds the profile.
          const handedOff = code === 0 && Date.now() - spawnedAt < this._handoffMs;
          const err = new Error(handedOff
            ? 'Chrome handed off to another Chrome already using the Neo profile'
            : `Chrome exited before its pipe answered (code=${code} signal=${signal})`);
          err.handedOff = handedOff;
          fail(err);
          return;
        }
        if (this.mux === mux) this._closeGate();
        if (this.running && !proc.__echoReplaced) {
          const life = this._chromeUpAt ? Date.now() - this._chromeUpAt : 0;
          this._chromeUpAt = 0;
          this._clearHealthyTimer();
          if (life < this._healthyMs) {
            // Up, then dead within a minute: the same crash loop as one that
            // never answered, just slower. It climbs the ladder.
            this._noteChromeFailure(
              `Chrome died ${Math.round(life / 1000)}s after starting (code=${code} signal=${signal})`);
          } else {
            // Ran a good while first: a one-off. Start the ladder over.
            this._resetRecovery();
            this.lastError = `Chrome exited (code=${code} signal=${signal}); relaunching`;
          }
          this._scheduleRestart('chrome-exit');
        }
      });
      proc.on('error', (err) => {
        this._log('Chrome spawn error: ' + err.message);
        if (this.chromeProc === proc) this.chromeProc = null;
        if (!settled) return fail(err);
        if (this.running) this._scheduleRestart('chrome-error');
      });
      const io = proc.stdio || [];
      if (!io[3] || !io[4]) {
        fail(new Error('Chrome started without its debugging pipe'));
        return;
      }
      mux = new Multiplexer(new PipeTransport(io[3], io[4]));
      mux.call('Browser.getVersion', {}, this._cdpWaitMs)
        .then(() => this._openGate(mux))
        .then(() => {
          if (settled) return;
          settled = true;
          this.mux = mux;
          this._chromeUpAt = Date.now();
          this._armHealthyTimer();
          this._log(`Chrome is up; CDP gate listening on 127.0.0.1:${this.gatePort} (token required).`);
          this.emit('chrome-ready');
          resolve();
        })
        .catch((e) => {
          if (settled) return;
          // A closed pipe is the exit's story to tell (hand-off or crash);
          // give it a moment before calling it a plain timeout.
          if (mux.closed) {
            setTimeout(() => fail(new Error('Chrome closed its pipe: ' + e.message)), 3000);
            return;
          }
          fail(new Error('Chrome did not answer on its pipe: ' + e.message));
        });
    });
  }

  /** Put the authenticated gate in front of a live multiplexer. A fresh token
   *  per bridge start; the old gate (if any) is closed first. */
  async _openGate(mux) {
    this._closeGate();
    const token = mintToken();
    const gate = new CdpGate({ mux, token });
    // main.js keeps the display awake while a session is attached.
    gate.on('session', (e) => this.emit('cdp-session', e));
    const port = await gate.listen(0);
    this.gate = gate;
    this.gatePort = port;
    this._gateToken = token;
  }

  _closeGate() {
    const gate = this.gate;
    this.gate = null;
    this.gatePort = 0;
    this._gateToken = null;
    if (gate) gate.close().catch(() => {});
    if (this.mux) {
      try { this.mux.close(); } catch (_e) { /* ignore */ }
      this.mux = null;
    }
  }

  _launchTunnel(cfg) {
    return new Promise((resolve, reject) => {
      const cfPath = detectCloudflaredPath(cfg.cloudflaredPath);
      if (!cfPath) {
        const hint =
          process.platform === 'darwin'
            ? 'brew install cloudflared'
            : process.platform === 'win32'
            ? 'choco install cloudflared (or download from Cloudflare)'
            : 'install cloudflared from your package manager';
        return reject(
          new Error(`cloudflared not found on PATH. Install it: ${hint}`)
        );
      }
      const port = this.gatePort;
      if (!port) {
        return reject(new Error('the CDP gate is not up yet; nothing to tunnel'));
      }
      // The tunnel reaches the GATE, never Chrome: every request through it
      // still has to present the bearer token.
      const args = [
        'tunnel',
        '--url',
        `http://127.0.0.1:${port}`,
        '--no-autoupdate'
      ];
      if (this._forceHttp2) {
        // QUIC (UDP) is blocked on this network — a previous tunnel minted a
        // URL and then died young. http2 rides plain TCP and gets through.
        args.push('--protocol', 'http2');
      }
      this._log('Starting cloudflared outbound tunnel…');
      const proc = spawn(cfPath, args,
        { stdio: ['ignore', 'pipe', 'pipe'], cwd: NEUTRAL_CWD });
      this.tunnelProc = proc;
      let settled = false;
      this._tunnelTail = [];
      const onData = (buf) => {
        const s = buf.toString();
        this._noteTunnelOutput(s);
        const m = s.match(TRYCLOUDFLARE_RE);
        if (m && !settled) {
          settled = true;
          this.tunnelUrl = m[0];
          this._tunnelUpAt = Date.now();
          this._log('Tunnel URL: ' + this.tunnelUrl);
          this._emitStatus();
          resolve();
        }
      };
      // cloudflared prints the URL banner on stderr (sometimes stdout).
      proc.stdout.on('data', onData);
      proc.stderr.on('data', onData);
      // WHY 'close' AND NOT 'exit': the
      // process ending and its stdio draining are two different events.
      // 'exit' fires the instant cloudflared is gone, while the last chunk
      // it wrote to stderr may still be sitting unread in the pipe — so
      // rejecting on 'exit' reported the failure with cloudflared's DYING
      // WORDS still in flight. The device row read 'exited before a tunnel
      // URL appeared' followed by the greeting and 'Requesting new quick
      // Tunnel…' and nothing else, three fixes deep, because the one line
      // that said why arrived microseconds too late to be included.
      // 'close' fires only once stdout and stderr are both closed, so the
      // tail is complete by then. The 30s guard below still bounds the wait.
      const onGone = (code, signal) => {
        if (proc.__echoReplaced) return; // killed on purpose; a recovery owns the state now
        this.tunnelProc = null;
        this.tunnelUrl = null;
        this._emitStatus();
        if (!settled) {
          settled = true;
          reject(new Error(exitReason(code, signal)));
        } else if (this.running) {
          this._recoverTunnel('tunnel-exit');
        }
      };
      proc.on('exit', (code, signal) => {
        // Log it, but let the streams finish; 'close' does the settling.
        this._log(`cloudflared exited (code=${code} signal=${signal}).`);
      });
      proc.on('close', onGone);
      proc.on('error', (err) => {
        if (!settled) {
          settled = true;
          reject(err);
        }
      });
      // Guard: if no URL within 30s, treat as failure.
      setTimeout(() => {
        if (!settled) {
          settled = true;
          reject(new Error('cloudflared did not produce a URL within 30s'));
        }
      }, 30000);
    });
  }

  /** Start the device heartbeat and keep it running for the app's lifetime.
   *  This is PRESENCE, not just bridge state: once the device is paired the
   *  beat always fires (bridge on, off, or broken), so the server can show
   *  "Mac mini: app online, bridge error: cloudflared not found" instead of
   *  the silence that made a broken bridge indistinguishable from a sleeping
   *  Mac. Idempotent. */
  startPresence() {
    if (this.heartbeatTimer) return;
    const cfg = config.load();
    if (!cfg.secret) return; // not paired yet — main.js calls again after pairing
    const beat = () => this._heartbeatOnce(config.load());
    // Fire immediately so the server sees us online fast, then on cadence.
    beat();
    this.heartbeatTimer = setInterval(beat, cfg.heartbeatMs || 30000);
  }

  _startHeartbeat(_cfg) {
    this.startPresence();
  }

  _stopHeartbeat() {
    if (this.heartbeatTimer) {
      clearInterval(this.heartbeatTimer);
      this.heartbeatTimer = null;
    }
  }

  /** Probe the tunnel END-TO-END (public URL → cloudflared edge → local
   *  Chrome). cloudflared can silently lose its hostname after a laptop nap
   *  while the process lives on — heartbeats then advertise a DEAD url and
   *  the server "prefers" a bridge it can never reach (seen as
   *  NXDOMAIN on a url still being registered). */
  _probeTunnel() {
    return new Promise((resolve) => {
      if (!this.tunnelUrl) return resolve(false);
      fetch(this.tunnelUrl.replace(/\/+$/, '') + '/json/version', {
        headers: { Authorization: 'Bearer ' + (this._gateToken || '') },
        signal: AbortSignal.timeout(8000)
      })
        .then((res) => resolve(res.status === 200))
        .catch(() => resolve(false));
    });
  }

  _safeSetup() {
    if (!this._setupState) return undefined;
    try {
      return this._setupState() || undefined;
    } catch (_e) {
      return undefined;
    }
  }

  async _heartbeatOnce(cfg) {
    if (!cfg.secret) return;
    if (this._beating) return; // don't stack beats on a slow network
    this._beating = true;
    try {
      await this._beatInner(cfg);
    } finally {
      this._beating = false;
    }
  }

  async _beatInner(cfg) {
    // Keep Neo's own browser current (it has no updater of its own): at most
    // a daily index check, downloads in the background, picked up on the
    // next launch. Never blocks the beat.
    if (this.browser && this.browser.ownIdentity) {
      ownBrowser.refresh(Object.assign({
        log: (line) => this._log(line),
        inUse: this.browser.path || null,
        allow: cfg.autoInstallChrome !== false
      }, this._ownBrowserDeps)).catch(() => {});
    }
    // Include the tunnel url ONLY when it answers end-to-end right now —
    // a dead url advertised to the server is worse than none.
    let cdpUrl = null;
    const relayMode = this.running && this._transport(cfg) === 'relay';
    const relayUp = relayMode && this._relayAlive();
    if (relayMode) {
      // The relay's liveness is its own ping/pong with the server; there is
      // no public URL to probe. BACKSTOP like the tunnel's below: on, no
      // relay, nothing pending -> start one.
      if (!relayUp && !this._relayRetryTimer && !this._relayConnecting) {
        this._ensureRelay(cfg).catch(() => {});
      }
    } else if (this.running && this.tunnelUrl) {
      const alive = await this._probeTunnel();
      if (alive) {
        this._tunnelProbeFails = 0;
        cdpUrl = this.tunnelUrl;
      } else {
        this._tunnelProbeFails = (this._tunnelProbeFails || 0) + 1;
        this._log(`Tunnel probe failed (${this._tunnelProbeFails}/2) — ${this.tunnelUrl}`);
        if (this._tunnelProbeFails >= 2) {
          this._tunnelProbeFails = 0;
          this._recoverTunnel('tunnel-stale');
        }
      }
    }
    // BACKSTOP: a bridge that is on but has no tunnel must ALWAYS have a
    // retry pending or a launch in flight. On a Windows VM
    // a scheduled retry evaporated across a VM suspend/resume and the bridge
    // sat "running, no tunnel, nothing pending" for over an hour, invisibly.
    // The heartbeat is the one loop proven to keep firing through all of it,
    // so it owns the invariant. It only acts when NOTHING is pending — the
    // deliberate 429/short-death backoff windows stay honored.
    if (!relayMode && this.running && !this.tunnelUrl && !this._tunnelRetryTimer &&
        !this._tunnelLaunching) {
      this._log('No tunnel and no retry pending — the heartbeat is starting one.');
      this._ensureTunnel(cfg).catch(() => {});
    }
    const url = require('./server').base(cfg) + '/api/desktop/register';
    const payload = {
      secret: cfg.secret,
      label: deviceLabel(),
      version: require('./package.json').version,
      platform: process.platform,
      arch: process.arch,
      // The updater's own view of itself. Without it the server can see the
      // version a Mac is ON and the version it publishes, but not WHY the gap
      // persists — and "holding for 30 leaked tabs" reads identically to "up
      // to date".
      update: this._updateState ? this._updateState() : undefined,
      // The iMessage relay's own view of itself. It runs beside the bridge
      // (no Chrome, no tunnel) and used to report NOWHERE: from the server,
      // "relay off", "Full Disk Access denied" and "working, no texts yet"
      // were one indistinguishable silence, which is how the channel sat at
      // zero stored messages for months. Its lastError already
      // carries the human fix; this is the wire that delivers it.
      imessage: this._imessageState ? this._imessageState() : undefined,
      terminal: this._terminalState ? this._terminalState() : undefined,
      // What this Mac has and hasn't granted Neo (Accessibility, Full Disk
      // Access, Screen Recording, Automation -> Messages, open at login).
      // The web app's "Finish setting up Neo" card lists whatever is
      // missing. A getter that throws must never cost the beat.
      setup: this._safeSetup(),
      bridge: {
        running: this.running,
        lastError: this.lastError || this.beatError,
        // cloudflared's own last words. The server logs these, so a bridge
        // that won't come up can be diagnosed from Neo instead of from the
        // machine's log window.
        tunnelLog: this._tunnelTail.slice(-4),
        // Seconds until the pending retry fires (null = none pending). Lets
        // the server tell "waiting out a backoff window" from "stuck".
        retryInSecs: (relayMode ? this._relayRetryAt : this._tunnelRetryAt)
          ? Math.max(0, Math.round(((relayMode ? this._relayRetryAt : this._tunnelRetryAt) -
              Date.now()) / 1000))
          : null,
        // 0.9.0+: which transport carries CDP, and whether it is up.
        transport: this.running ? (relayMode ? 'relay' : 'tunnel') : undefined,
        relayUp: relayMode ? relayUp : undefined,
        // 0.8.8+: the browser self-heal ladder's state (null = healthy).
        recovery: this._recoveryView(),
        // 0.9.3+: an open clean sign-in window (null = none).
        cleanSignin: this._cleanSigninView(),
        // 0.9.4+: which browser the bridge runs (own CfT vs the shared
        // Google Chrome) and how the one-time profile migration went.
        browser: this._browserView()
      },
      // 0.8.8+: the last remote command (restart_browser, ...) and its result.
      command: this.lastCommand || undefined
    };
    if (relayUp) {
      // No URL of our own: the server publishes its relay listener for us.
      payload.cdp_relay = true;
      payload.cdp_token = this._gateToken;
    } else if (cdpUrl) {
      payload.cdp_url = cdpUrl;
      // The gate's bearer token rides the device-secret-authenticated beat
      // and nowhere else. The server needs it for every CDP connect.
      payload.cdp_token = this._gateToken;
    }
    try {
      const res = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      if (res.status === 200) {
        const data = await res.json().catch(() => ({}));
        if (data && data.ok) {
          // "registered" (tray green) still means: the server has a LIVE
          // tunnel for us. A presence-only ack doesn't turn the light on.
          const live = relayUp
            ? !!(data.cdp_relay && data.cdp_relay.active)
            : !!cdpUrl;
          if (live && !this.registered) {
            this._log('Registered with Neo server (online' + (relayUp ? ', via relay' : '') + ').');
          }
          this.registered = live;
          // The beat got through — whatever stopped the last one is over.
          this.beatError = null;
          // The server's id for this device: the web app's setup card
          // matches it to pick THIS Mac out of several.
          if (data.device_id) this.deviceId = String(data.device_id);
          // Tab ownership: the targets Neo still claims here.
          // The page reaper may close an idle page OUTSIDE this list even
          // while the pane's CDP session is attached to it.
          if (Array.isArray(data.neo_targets)) {
            this._neoTargets = {
              ids: data.neo_targets.map((x) => (x && typeof x === 'object' ? x.id : x))
                .filter((x) => typeof x === 'string' && x),
              at: Date.now()
            };
          }
          if (live) this.lastError = null;
          // Someone tapped "Update" in Neo. The heartbeat is the only
          // inbound channel a Mac behind a home router has, so the command
          // comes back on the reply to our own beat.
          if (data.update_now && this._onUpdateCommand) {
            const want = data.update_now.version || '';
            const force = !!data.update_now.force;
            if (this._updateCommandFor !== want || force) {
              this._updateCommandFor = want;
              this._log(`Neo asked this ${process.platform === 'win32' ? 'PC' : 'Mac'} to install ${want || 'the update'}` +
                (force ? ' (forced: relaunch even if current).' : '.'));
              Promise.resolve()
                .then(() => this._onUpdateCommand(want, { force }))
                .catch((e) => this._log('Update failed: ' + (e && e.message ? e.message : e)));
            }
          }
          // 0.8.8+: remote recovery commands, delivered exactly like the
          // update above (the reply to our own beat is the only inbound
          // channel a machine behind a home router has).
          if (data.command && typeof data.command === 'object') {
            this.handleCommand(data.command).catch(() => {});
          }
        } else {
          this.registered = false;
          this.beatError = 'Server returned 200 but ok=false.';
        }
      } else if (res.status === 401) {
        this.registered = false;
        this.beatError = 'Heartbeat rejected (401) — device token revoked? Re-pair from the Neo app.';
        this._log(this.beatError);
      } else {
        this.registered = false;
        this.beatError = 'Heartbeat HTTP ' + res.status + '.';
        this._log(this.beatError);
      }
    } catch (e) {
      this.registered = false;
      this.beatError = 'Heartbeat network error: ' + (e && e.message ? e.message : e);
      // Network blips are normal; log quietly.
      this._log(this.beatError);
    }
    this._emitStatus();
  }

  _scheduleRestart(reason) {
    if (this._restarting || !this.running) return;
    this._restarting = true;
    this.registered = false;
    // The first recovery after a healthy run is quick (1.5s, as before); a
    // streak of failures backs off 5s, 10s, 20s ... up to the cap, forever.
    const delay = this._chromeFails > 0 ? this._nextRestartDelay() : 1500;
    this._restartAt = Date.now() + delay;
    this._log(`Recovering bridge (reason: ${reason}) in ${Math.round(delay / 1000)}s…`);
    this._emitStatus();
    // Tear down whatever's left, then bring the whole thing back up. The
    // presence heartbeat keeps running so the outage is visible server-side.
    this._killProcs();
    this._restartTimer = setTimeout(async () => {
      this._restartTimer = null;
      this._restartAt = 0;
      this._restarting = false;
      if (!this.running) return;
      try {
        await this._escalate();
      } catch (e) {
        // A recovery step that fails (permissions, a busy file) must never
        // cost the relaunch itself.
        this._log('Recovery step failed: ' + (e && e.message ? e.message : e));
      }
      if (!this.running) return;
      try {
        await this._bringUp(config.load());
        this._log('Bridge recovered.');
      } catch (e) {
        const why = String(e && e.message ? e.message : e);
        this._noteChromeFailure(why);
        this._log('Recovery failed: ' + why);
        if (this.running) this._scheduleRestart('retry');
      }
    }, delay);
  }

  _nextRestartDelay() {
    this._restartBackoffMs = this._restartBackoffMs
      ? Math.min(this._restartBackoffMs * 2, this._restartCapMs)
      : this._restartFirstMs;
    return this._restartBackoffMs;
  }

  _clearRestartTimer() {
    if (this._restartTimer) {
      clearTimeout(this._restartTimer);
      this._restartTimer = null;
    }
    this._restartAt = 0;
    this._restarting = false;
  }

  _armHealthyTimer() {
    this._clearHealthyTimer();
    this._healthyTimer = setTimeout(() => {
      this._healthyTimer = null;
      if (this._chromeFails > 0 || this.recovery) {
        this._log(`Browser healthy again after ${this._chromeFails} failed launch(es).`);
      }
      this._resetRecovery();
      this._emitStatus();
    }, this._healthyMs);
    if (this._healthyTimer.unref) this._healthyTimer.unref();
  }

  _clearHealthyTimer() {
    if (this._healthyTimer) {
      clearTimeout(this._healthyTimer);
      this._healthyTimer = null;
    }
  }

  _resetRecovery() {
    this._chromeFails = 0;
    this._restartBackoffMs = 0;
    this._stepsDone = new Set();
    this.recovery = null;
  }

  /** One more failed Chrome launch (or a Chrome that died young). Feeds the
   *  ladder and the dashboard. */
  _noteChromeFailure(why) {
    this._chromeFails += 1;
    const finalTried = this._stepsDone.has('fresh-profile');
    this.recovery = {
      state: finalTried ? 'down' : 'recovering',
      failures: this._chromeFails,
      step: (this.recovery && this.recovery.step) || null,
      steps: Array.from(this._stepsDone),
      reason: String(why || '').slice(0, 300),
      at: Date.now()
    };
    this.lastError = (finalTried ? 'browser down' : 'browser recovering') +
      ` (attempt ${this._chromeFails}` +
      (this.recovery.step ? `, last step: ${this.recovery.step}` : '') +
      `): ${this.recovery.reason}`;
    this._log(this.lastError);
    this._emitStatus();
  }

  _recoveryView() {
    if (!this.recovery) return null;
    return Object.assign({}, this.recovery, {
      retryInSecs: this._restartAt
        ? Math.max(0, Math.round((this._restartAt - Date.now()) / 1000))
        : null
    });
  }

  /** Run the ladder rung this streak has reached, before the next launch. */
  async _escalate() {
    const n = this._chromeFails;
    if (n >= this._freshProfileAt && !this._stepsDone.has('fresh-profile')) {
      await this._clearLocks();
      this._freshProfile();
      return;
    }
    if (n >= this._dropCrashStateAt && !this._stepsDone.has('drop-crash-state')) {
      await this._clearLocks();
      this._dropCrashState();
      return;
    }
    if (n >= this._clearLocksAt) {
      await this._clearLocks();
    }
  }

  _markStep(step) {
    this._stepsDone.add(step);
    if (this.recovery) {
      this.recovery.step = step;
      this.recovery.steps = Array.from(this._stepsDone);
    }
    this._emitStatus();
  }

  /** Kill any Chrome holding the Neo profile and delete its Singleton lock
   *  files. Matches ONLY processes whose argv names this OS user's dedicated
   *  profile dir: never the person's everyday Chrome. */
  async _clearLocks() {
    this._log('Self-heal: closing any Chrome still holding the Neo profile and clearing its lock files.');
    await this._killProfileChrome();
    const removed = [];
    for (const f of SINGLETON_FILES) {
      try {
        if (removeLink(path.join(config.CHROME_PROFILE_DIR, f))) removed.push(f);
      } catch (e) {
        this._log(`Self-heal: could not remove ${f}: ${e && e.message ? e.message : e}`);
      }
    }
    this._log(removed.length
      ? `Self-heal: removed stale ${removed.join(', ')}.`
      : 'Self-heal: no stale lock files.');
    this._markStep('clear-locks');
  }

  /** Like _clearProfileOwner, but waits for the kill to finish so the next
   *  launch doesn't race a Chrome that is still on its way out. */
  _killProfileChrome() {
    return new Promise((resolve) => {
      let child;
      try {
        if (process.platform === 'win32') {
          const needle = config.CHROME_PROFILE_DIR.replace(/'/g, "''");
          const ps =
            "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe' OR Name='msedge.exe'\" | " +
            `Where-Object { $_.CommandLine -like '*${needle}*' } | ` +
            'ForEach-Object { Stop-Process -Id $_.ProcessId -Force }';
          child = spawn('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', ps], {
            stdio: 'ignore',
            windowsHide: true
          });
        } else {
          child = spawn('pkill', ['-9', '-f', config.CHROME_PROFILE_DIR], { stdio: 'ignore' });
        }
      } catch (_e) {
        resolve();
        return;
      }
      const done = () => setTimeout(resolve, 300);
      const guard = setTimeout(done, 10000);
      child.on('exit', () => { clearTimeout(guard); done(); });
      child.on('error', () => { clearTimeout(guard); done(); });
    });
  }

  /** Move the rebuildable, crash-prone profile state aside. Cookies, logins
   *  and site storage stay, so nothing is signed out. Moved (not deleted) to
   *  CONFIG_DIR/chrome-recovery/<stamp>/ so a person can look at it. */
  _dropCrashState() {
    const profile = config.CHROME_PROFILE_DIR;
    const dest = path.join(config.CONFIG_DIR, 'chrome-recovery', stamp());
    const moved = [];
    for (const rel of CRASH_PRONE_PATHS) {
      const src = path.join(profile, rel);
      try {
        fs.lstatSync(src);
      } catch (_e) {
        continue;
      }
      try {
        const to = path.join(dest, rel);
        fs.mkdirSync(path.dirname(to), { recursive: true });
        fs.renameSync(src, to);
        moved.push(rel);
      } catch (e) {
        // A rename across volumes or of a busy file: delete it instead, it
        // is all rebuildable cache.
        try {
          fs.rmSync(src, { recursive: true, force: true });
          moved.push(rel + ' (deleted)');
        } catch (e2) {
          this._log(`Self-heal: could not clear ${rel}: ${e2 && e2.message ? e2.message : e2}`);
        }
      }
    }
    this._log(moved.length
      ? `Self-heal: moved crash-prone browser state aside (kept cookies and logins): ${moved.join(', ')}.`
      : 'Self-heal: no crash-prone browser state to clear.');
    this._pruneBackups(path.join(config.CONFIG_DIR, 'chrome-recovery'), null);
    this._markStep('drop-crash-state');
    return moved;
  }

  /** Last rung: move the whole profile aside to a dated backup and start
   *  clean. Signs the bridge out of every site; the backup keeps it all. */
  _freshProfile() {
    const profile = config.CHROME_PROFILE_DIR;
    const backup = `${profile}.broken-${stamp()}`;
    let ok = false;
    try {
      fs.lstatSync(profile);
      fs.renameSync(profile, backup);
      ok = true;
    } catch (e) {
      if (e && e.code === 'ENOENT') {
        ok = true;
      } else {
        this._log(`Self-heal: could not move the profile aside: ${e && e.message ? e.message : e}`);
      }
    }
    if (ok) {
      this._log(
        `Self-heal: started a FRESH browser profile; the old one is kept at ${path.basename(backup)}. ` +
          'Sites the bridge was signed in to will need a sign-in again.');
      this._pruneBackups(path.dirname(profile), path.basename(profile) + '.broken-');
    }
    this._markStep('fresh-profile');
    return ok ? backup : null;
  }

  /** Keep the newest PROFILE_BACKUPS_KEPT entries in a dir (optionally only
   *  names with a prefix). A crash-looping Mac must not fill its disk. */
  _pruneBackups(dir, prefix) {
    try {
      const names = fs.readdirSync(dir)
        .filter((n) => (prefix ? n.startsWith(prefix) : true))
        .sort();
      for (const n of names.slice(0, Math.max(0, names.length - PROFILE_BACKUPS_KEPT))) {
        try {
          fs.rmSync(path.join(dir, n), { recursive: true, force: true });
        } catch (_e) { /* ignore */ }
      }
    } catch (_e) { /* ignore */ }
  }

  /** A remote command from Neo, off the heartbeat reply. Each id runs once.
   *    restart_browser       kill + relaunch the bridge Chrome (bridge on)
   *    reset_browser_profile clear locks + drop crash-prone state, relaunch;
   *                          {full: true} starts a fresh profile instead
   *    relaunch_app          quit and relaunch the whole app
   *    clean_signin          (0.9.3) close the piped Chrome, open the SAME
   *                          profile as a plain window at args.url with NO
   *                          automation attached, wait for the person to quit
   *                          it (or args.timeout_mins / end_clean_signin),
   *                          then bring the bridge back
   *    end_clean_signin      close that window now and bring the bridge back */
  async handleCommand(command) {
    const id = String((command && command.id) || '');
    const cmd = String((command && command.cmd) || '');
    if (!id || this._commandsSeen.has(id)) return null;
    this._commandsSeen.add(id);
    this._log(`Neo sent a remote command: ${cmd}.`);
    const result = { id, cmd, ok: false, error: null, at: Date.now() };
    try {
      if ((cmd === 'restart_browser' || cmd === 'reset_browser_profile') && this._cleanSignin) {
        // An explicit recovery ask outranks the open sign-in window.
        await this._endCleanSignin(`superseded by ${cmd}`, { resume: false });
      }
      if (cmd === 'clean_signin') {
        const args = command.args || {};
        await this.cleanSignin({ url: args.url, timeoutMins: args.timeout_mins, id });
      } else if (cmd === 'end_clean_signin') {
        if (!this._cleanSignin) throw new Error('no clean sign-in window is open');
        await this._endCleanSignin('ended by Neo');
      } else if (cmd === 'restart_browser') {
        await this.restartBrowser('remote');
      } else if (cmd === 'reset_browser_profile') {
        await this.resetBrowserProfile({ full: !!(command.args && command.args.full) });
      } else if (cmd === 'relaunch_app') {
        if (!this._onRelaunchApp) throw new Error('this app cannot relaunch itself');
        result.ok = true;
        this.lastCommand = result;
        // The beat carrying this command is already on the wire; the NEW
        // process reports the result from config on its first beat.
        try { config.save({ lastRemoteCommand: result }); } catch (_e) { /* ignore */ }
        this._emitStatus();
        await this._onRelaunchApp();
        return result;
      } else {
        throw new Error(`unknown command ${cmd}`);
      }
      result.ok = true;
    } catch (e) {
      result.error = String(e && e.message ? e.message : e).slice(0, 300);
      this._log(`Remote command ${cmd} failed: ${result.error}`);
    }
    this.lastCommand = result;
    this._emitStatus();
    return result;
  }

  _cleanSigninView() {
    const c = this._cleanSignin;
    if (!c) return null;
    let host = '';
    try { host = new URL(c.url).host; } catch (_e) { /* validated at open */ }
    return {
      active: true,
      host,
      since: c.since,
      endsInSecs: Math.max(0, Math.round((c.endsAt - Date.now()) / 1000))
    };
  }

  /** CLEAN SIGN-IN. Close the piped bridge Chrome and open the
   *  SAME profile as an ordinary Chrome window at `url` — no debugging pipe,
   *  no automation switches — so a person can sign in to a site (Google) that
   *  refuses automated browsers. Resolves once the window is up; the session
   *  then runs on its own and ends when the person quits that Chrome, at the
   *  timeout, or on end_clean_signin. Ending it brings the bridge back. */
  async cleanSignin(opts) {
    const o = opts || {};
    if (this._cleanSignin) throw new Error('a clean sign-in window is already open');
    const url = validCleanSigninUrl(o.url);
    const mins = cleanSigninMinutes(o.timeoutMins);
    const cfg = config.load();
    // The same browser the bridge runs: after the move to Neo's own browser
    // the profile's cookies are keyed to it, and opening it in Google Chrome
    // would both lose them and bring back the shared-app confusion.
    const pick = this._plainBrowser(cfg);
    if (!pick) throw new Error('no browser to open a sign-in window in (Google Chrome not found, or Neo\'s own browser is missing)');
    const chromePath = pick.path;
    const wasRunning = this.running;
    let host = '';
    try { host = new URL(url).host; } catch (_e) { /* validated */ }
    this._log(`Clean sign-in: closing the automated browser and opening ${host} with no automation attached…`);
    // Pause the bridge. running=false is what keeps every relaunch path
    // (crash restart, tunnel/relay retries, the heartbeat backstop) quiet:
    // they all bail on !this.running. Presence keeps beating.
    this.running = false;
    this._clearRestartTimer();
    this._clearHealthyTimer();
    this._resetRecovery();
    this._stopActivityWatch();
    this._killProcs();
    this.registered = false;
    // The piped Chrome must be fully gone, or the plain launch just hands
    // off to it — and inherits its pipe-driven state.
    await this._killProfileChrome();
    const now = Date.now();
    const session = {
      id: o.id || null, url, since: now, endsAt: now + mins * this._cleanMinuteMs,
      wasRunning, proc: null, timer: null, ending: null
    };
    this._cleanSignin = session;
    let proc;
    try {
      try { fs.mkdirSync(config.CHROME_PROFILE_DIR, { recursive: true }); } catch (_e) { /* ignore */ }
      const args = cleanSigninArgs(config.CHROME_PROFILE_DIR, url);
      args.splice(args.length - 1, 0, ...pick.args);
      proc = this._spawnClean(chromePath, args);
    } catch (e) {
      await this._endCleanSignin('could not open the window');
      throw e;
    }
    session.proc = proc;
    const early = await new Promise((resolve) => {
      const t = setTimeout(() => { cleanup(); resolve(null); }, this._cleanSettleMs);
      const onExit = (code, signal) => { cleanup(); resolve({ code, signal }); };
      const onError = (err) => { cleanup(); resolve({ error: err }); };
      const cleanup = () => {
        clearTimeout(t);
        proc.removeListener('exit', onExit);
        proc.removeListener('error', onError);
      };
      proc.on('exit', onExit);
      proc.on('error', onError);
    });
    if (early) {
      session.proc = null;
      await this._endCleanSignin('the window closed at once');
      throw new Error(early.error
        ? 'could not open Chrome: ' + early.error.message
        : `Chrome exited at once (code=${early.code} signal=${early.signal})`);
    }
    proc.on('exit', () => {
      if (this._cleanSignin === session && session.proc === proc) {
        session.proc = null;
        this._endCleanSignin('closed by the person').catch(() => {});
      }
    });
    proc.on('error', () => {});
    session.timer = setTimeout(() => {
      session.timer = null;
      if (this._cleanSignin === session) {
        this._endCleanSignin(`timed out after ${mins} min`).catch(() => {});
      }
    }, mins * this._cleanMinuteMs);
    if (session.timer.unref) session.timer.unref();
    this._log(`Clean sign-in window is open (closes in ${mins} min at the latest). ` +
      'Sign in, then quit that Chrome; the bridge comes back by itself.');
    this._emitStatus();
    this._heartbeatOnce(cfg).catch(() => {});
    return { host, minutes: mins };
  }

  /** Close the clean window (if still open), then restart the bridge if it
   *  was on. Idempotent: a second caller waits for the first. */
  _endCleanSignin(why, opts) {
    const session = this._cleanSignin;
    if (!session) return Promise.resolve();
    if (session.ending) return session.ending;
    const resume = !(opts && opts.resume === false);
    session.ending = (async () => {
      this._log(`Clean sign-in ending (${why}).`);
      if (session.timer) { clearTimeout(session.timer); session.timer = null; }
      const proc = session.proc;
      session.proc = null;
      if (proc && proc.exitCode === null && proc.signalCode === null) {
        // SIGTERM, not -9: Chrome flushes its cookie store on a clean
        // shutdown, and the cookie IS the sign-in this whole mode exists for.
        await new Promise((resolve) => {
          const guard = setTimeout(resolve, 10000);
          proc.once('exit', () => { clearTimeout(guard); resolve(); });
          try { proc.kill('SIGTERM'); } catch (_e) { clearTimeout(guard); resolve(); }
        });
      }
      // Anything still holding the profile (a helper, a second window the
      // person opened) would make the piped relaunch hand off.
      await this._killProfileChrome();
      this._cleanSignin = null;
      const outcome = { id: session.id ? session.id + ':end' : null, why };
      if (resume && session.wasRunning) {
        this._log('Clean sign-in done; restarting the bridge browser.');
        try {
          await this.start();
        } catch (e) {
          outcome.error = String(e && e.message ? e.message : e).slice(0, 300);
        }
      } else {
        this._emitStatus();
      }
      // Report the end on the beat as its own result, so Neo can say "the
      // sign-in window closed at 10:42 and the bridge is back".
      if (session.id) {
        this.lastCommand = {
          id: outcome.id, cmd: 'end_clean_signin', ok: !outcome.error,
          error: outcome.error || null, at: Date.now(), reason: String(why).slice(0, 120)
        };
      }
      this._emitStatus();
      this._heartbeatOnce(config.load()).catch(() => {});
    })();
    return session.ending;
  }

  /** Kill and relaunch the bridge Chrome now. Turns the bridge on if it was
   *  off (a remote restart IS asking for a browser). A fresh streak: the
   *  ladder starts over. */
  async restartBrowser(why) {
    this._log(`Restarting the browser (${why || 'asked'})…`);
    this._clearRestartTimer();
    this._clearHealthyTimer();
    this._resetRecovery();
    if (!this.running) {
      config.save({ bridgeWanted: true });
      // start() keeps the bridge on and recovering if Chrome won't come up.
      return this.start();
    }
    this._stopActivityWatch();
    this._killProcs();
    await this._killProfileChrome();
    try {
      await this._bringUp(config.load());
      this._log('Browser restarted.');
    } catch (e) {
      const msg = String(e && e.message ? e.message : e);
      this._noteChromeFailure(msg);
      this._scheduleRestart('restart-failed');
      throw e;
    }
  }

  /** The ladder on demand: clear locks and drop crash-prone state (default),
   *  or start a fresh profile ({full: true}), then relaunch. */
  async resetBrowserProfile(opts) {
    const full = !!(opts && opts.full);
    this._log(`Resetting the browser profile (${full ? 'fresh profile' : 'crash-prone state only'})…`);
    this._clearRestartTimer();
    this._clearHealthyTimer();
    const wasRunning = this.running;
    this._stopActivityWatch();
    this._killProcs();
    await this._clearLocks();
    if (full) this._freshProfile();
    else this._dropCrashState();
    const done = Array.from(this._stepsDone);
    this._resetRecovery();
    this._log(`Profile reset done (${done.join(', ')}); relaunching.`);
    if (!wasRunning) {
      config.save({ bridgeWanted: true });
      return this.start();
    }
    try {
      await this._bringUp(config.load());
    } catch (e) {
      this._noteChromeFailure(String(e && e.message ? e.message : e));
      this._scheduleRestart('reset-failed');
      throw e;
    }
  }

  _killProcs() {
    this._clearTunnelRetry();
    this._closeRelay();
    if (this.tunnelProc) {
      try {
        this.tunnelProc.kill();
      } catch (_e) {
        /* ignore */
      }
      this.tunnelProc = null;
    }
    this._closeGate();
    if (this.chromeProc) {
      try {
        this.chromeProc.__echoReplaced = true;
        this.chromeProc.kill();
      } catch (_e) {
        /* ignore */
      }
      this.chromeProc = null;
    }
    this.tunnelUrl = null;
  }

  async stop() {
    this.running = false;
    if (this._cleanSignin) {
      // Quitting (or an update relaunch) must never wait on a sign-in window,
      // and must not restart the bridge behind its own stop.
      this._cleanSignin.wasRunning = false;
      this._endCleanSignin('bridge-stopped').catch(() => {});
    }
    this._clearRestartTimer();
    this._clearHealthyTimer();
    this._resetRecovery();
    // Presence heartbeat stays up — the server should see "device online,
    // bridge off", not silence. Tell it immediately (clears our tunnel).
    this._stopActivityWatch();
    this._killProcs();
    this.registered = false;
    this._emitStatus();
    this._log('Bridge stopped.');
    this._heartbeatOnce(config.load()).catch(() => {});
  }
}

module.exports = {
  cdpTransport,
  cleanSigninArgs,
  cleanSigninMinutes,
  validCleanSigninUrl,
  CLEAN_SIGNIN_DEFAULT_MINS,
  CLEAN_SIGNIN_MAX_MINS,
  Bridge,
  detectChromePath,
  detectCloudflaredPath,
  deviceLabel,
  exitReason,
  CRASH_PRONE_PATHS,
  SINGLETON_FILES
};

// Allow running the bridge standalone for debugging: `node bridge.js`
if (require.main === module) {
  const b = new Bridge();
  b.on('log', (l) => console.log('[bridge]', l));
  b.on('status', (s) => console.log('[status]', JSON.stringify(s)));
  b.start().catch((e) => {
    console.error('bridge failed:', e.message);
    process.exit(1);
  });
  const shutdown = async () => {
    await b.stop();
    process.exit(0);
  };
  process.on('SIGINT', shutdown);
  process.on('SIGTERM', shutdown);
}
