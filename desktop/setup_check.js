'use strict';
// Setup self-check (0.8.2): what this Mac has and hasn't granted Neo.
//
// A fresh install of Neo needs several macOS grants before it can do its job,
// and every one of them fails SILENTLY: no Accessibility and a computer-use
// run can't press a key; no Full Disk Access and the iMessage relay reads
// nothing; Automation -> Messages denied and an approved text never leaves.
// Each used to surface (if at all) as a symptom somewhere else. This module
// answers "what's missing" in one object; it rides the presence beat (so the
// web app's "Finish setting up Neo" card can list it) and drives the tray's
// "Setup checklist".
//
// PURE like old_copies.js: everything that touches the machine comes in
// through an injected `env`, so the rules are tested with fakes under node.
// macEnv() at the bottom is the real one.
//
// Rules, each one tested:
//   * Never prompts. A beat must not pop a TCC dialog: Accessibility is
//     queried with isTrustedAccessibilityClient(false), Automation is read
//     from evidence (the relay's last send), and the old-copies scan used
//     here never asks System Events for login items.
//   * Never throws. A probe that fails reports null/'unknown'.
//   * Non-darwin reports every macOS field as null ("not applicable"), which
//     the server keeps and the web app does not render as missing.
//   * TCC probes are cached (TCC_TTL_MS); the old-copies scan longer.
const path = require('path');

const TCC_TTL_MS = 60 * 1000;
const OLD_COPIES_TTL_MS = 10 * 60 * 1000;

// The exact System Settings panes. x-apple.systempreferences URLs still open
// the right pane on macOS 13+ (System Settings honours the legacy ids).
const PANE_BASE = 'x-apple.systempreferences:com.apple.preference.security?';
const PANES = {
  accessibility: PANE_BASE + 'Privacy_Accessibility',
  full_disk: PANE_BASE + 'Privacy_AllFiles',
  screen: PANE_BASE + 'Privacy_ScreenCapture',
  automation_messages: PANE_BASE + 'Privacy_Automation',
  login_item: 'x-apple.systempreferences:com.apple.LoginItems-Settings.extension'
};

// What each grant is FOR, in words a person can act on. The web app carries
// the same text (web/src/lib/setupChecklist.ts).
const ITEMS = [
  { key: 'accessibility', title: 'Accessibility',
    purpose: 'Lets Neo drive the keyboard and mouse when you ask it to use this Mac.' },
  { key: 'full_disk', title: 'Full Disk Access',
    purpose: 'Lets Neo read Messages so your iMessages reach Neo.' },
  { key: 'screen', title: 'Screen Recording',
    purpose: 'Lets Neo see the screen while it works on this Mac.' },
  { key: 'automation_messages', title: 'Automation → Messages',
    purpose: 'Lets Neo send the texts you approve through Messages.' },
  { key: 'login_item', title: 'Open at login',
    purpose: 'Keeps Neo running after a restart, so it stays reachable.' }
];

// Normalise Electron's getMediaAccessStatus vocabulary.
function mediaStatus(v) {
  const s = String(v || '');
  if (s === 'granted' || s === 'denied' || s === 'restricted' || s === 'not-determined') return s;
  return 'unknown';
}

// Probe read of chat.db: the only TCC-gated file whose readability is exactly
// the question. ENOENT (Messages never set up) proves nothing either way.
function probeFullDisk(env) {
  try {
    env.readProbe(path.join(env.home, 'Library', 'Messages', 'chat.db'));
    return 'granted';
  } catch (e) {
    const code = e && e.code;
    if (code === 'EPERM' || code === 'EACCES') return 'denied';
    return 'unknown';
  }
}

function appName(env) {
  const n = String(env.appName || '');
  if (/^neo\b/i.test(n)) return 'Neo';
  if (/^echo\b/i.test(n)) return 'Echo';
  return n || null;
}

// Should this launch (re)assert open-at-login? Paired, and the person has not
// switched it off. The flag is the person's choice; nothing else clears it.
function shouldEnsureLoginItem(cfg) {
  const c = cfg || {};
  return !!c.secret && c.openAtLoginDisabled !== true;
}

// What to do about the login item, given what macOS reports right now.
//
// If the user turned auto-launch off, leave it off. Until 0.8.4 the
// only "off" Neo honoured was its own tray toggle: switching Neo off in
// System Settings > General > Login Items was undone on the next launch.
//
// macOS cannot tell us WHO cleared a login item, so Neo infers it:
//   * It was ON the last time Neo looked, it is OFF now, and nothing that can
//     drop a login item happened in between (no update, no Echo->Neo rename)
//     -> the person switched it off. Record that as their setting, and
//     never turn it back on. The tray / Settings checkbox turns it on again.
//   * Neo has not seen it on yet (first launch, just paired), or this launch
//     follows an update or the rename (the cases that silently drop it)
//     -> (re)assert it, unless the person's setting is off.
// `phase` is 'launch' (may assert) or 'beat' (only ever observes).
// Returns { set: true|null, save: {...} } — `set` is what to apply to macOS,
// `save` the config patch (empty when nothing changed).
function loginItemDecision(cfg, current, opts) {
  const c = cfg || {};
  const o = opts || {};
  const save = {};
  if (!c.secret || typeof current !== 'boolean') return { set: null, save };
  const version = o.version || '';
  if (c.openAtLoginDisabled === true) {
    // Their setting is off. If they turned it back on in System Settings,
    // that is their setting too.
    if (current) {
      save.openAtLoginDisabled = false;
      save.openAtLoginSeenOn = true;
    }
    return { set: null, save };
  }
  if (current) {
    if (c.openAtLoginSeenOn !== true) save.openAtLoginSeenOn = true;
    if (o.phase === 'launch' && c.openAtLoginVersion !== version) save.openAtLoginVersion = version;
    return { set: null, save };
  }
  const dropBySystem = o.phase === 'launch' &&
    (!!o.renamed || c.openAtLoginSeenOn !== true || c.openAtLoginVersion !== version);
  if (dropBySystem) {
    save.openAtLoginSeenOn = true;
    save.openAtLoginVersion = version;
    return { set: true, save };
  }
  if (c.openAtLoginSeenOn === true) {
    // Was on, now off, nothing of ours in between: the person did it.
    save.openAtLoginDisabled = true;
    save.openAtLoginSeenOn = false;
  }
  return { set: null, save };
}

class SetupCheck {
  constructor(env) {
    this.env = env;
    this._tcc = null;
    this._tccAt = 0;
    this._oldCount = null;
    this._oldAt = 0;
    this._oldBusy = false;
  }

  _now() {
    return this.env.now ? this.env.now() : Date.now();
  }

  _tccProbe() {
    const env = this.env;
    const out = { accessibility: null, screen: null, full_disk: null };
    try {
      out.accessibility = !!env.isTrustedAccessibilityClient(false);
    } catch (_e) {
      out.accessibility = null;
    }
    try {
      out.screen = mediaStatus(env.getMediaAccessStatus('screen'));
    } catch (_e) {
      out.screen = 'unknown';
    }
    out.full_disk = probeFullDisk(env);
    return out;
  }

  // Old copies are a process list + folder scan; refreshed in the background
  // at most every OLD_COPIES_TTL_MS, and the beat reads the last count.
  _refreshOldCopies() {
    if (this._oldBusy || !this.env.countOldCopies) return;
    if (this._oldAt && this._now() - this._oldAt < OLD_COPIES_TTL_MS) return;
    this._oldBusy = true;
    Promise.resolve()
      .then(() => this.env.countOldCopies())
      .then((n) => { this._oldCount = typeof n === 'number' ? n : null; })
      .catch(() => { this._oldCount = null; })
      .then(() => { this._oldAt = this._now(); this._oldBusy = false; });
  }

  invalidate() {
    this._tccAt = 0;
    this._oldAt = 0;
  }

  get() {
    const env = this.env;
    let login = null;
    try {
      const s = env.getLoginItemSettings();
      login = s ? !!s.openAtLogin : null;
    } catch (_e) {
      login = null;
    }
    const base = {
      login_item: login,
      login_item_disabled: !!(env.config && env.config.openAtLoginDisabled === true),
      app_name: appName(env)
    };
    if (env.platform !== 'darwin') {
      return Object.assign(base, {
        accessibility: null, screen: null, full_disk: null,
        automation_messages: null, old_copies: null
      });
    }
    if (!this._tcc || this._now() - this._tccAt >= TCC_TTL_MS) {
      this._tcc = this._tccProbe();
      this._tccAt = this._now();
    }
    this._refreshOldCopies();
    let automation = 'unknown';
    try {
      const a = env.automationMessages ? env.automationMessages() : null;
      if (a === 'granted' || a === 'denied') automation = a;
    } catch (_e) {
      automation = 'unknown';
    }
    return Object.assign(base, this._tcc, {
      automation_messages: automation,
      old_copies: this._oldCount
    });
  }
}

// The checklist the tray and the setup window render. `ok` is true / false /
// null (null = can't tell, e.g. Automation before Neo has sent a text).
function checklist(setup) {
  const s = setup || {};
  const okOf = {
    accessibility: s.accessibility == null ? null : !!s.accessibility,
    full_disk: s.full_disk === 'granted' ? true : s.full_disk === 'denied' ? false : null,
    screen: s.screen === 'granted' ? true : s.screen == null || s.screen === 'unknown' ? null : false,
    automation_messages: s.automation_messages === 'granted' ? true
      : s.automation_messages === 'denied' ? false : null,
    login_item: s.login_item == null ? null : !!s.login_item
  };
  // A null field is "not applicable here" (non-darwin) — not listed at all.
  return ITEMS
    .filter((it) => s[it.key] != null)
    .map((it) => Object.assign({}, it, { ok: okOf[it.key], pane: PANES[it.key] }));
}

function missingCount(setup) {
  return checklist(setup).filter((i) => i.ok === false).length +
    ((setup && setup.old_copies) ? 1 : 0);
}

// Only ever hands shell.openExternal one of the fixed pane URLs above.
function paneFor(key) {
  return Object.prototype.hasOwnProperty.call(PANES, key) ? PANES[key] : null;
}

// The TCC service each grant lives under, for `tccutil reset <service> <id>`.
const TCC_SERVICES = {
  accessibility: 'Accessibility',
  screen: 'ScreenCapture',
  full_disk: 'SystemPolicyAllFiles',
  automation_messages: 'AppleEvents'
};

// What a Grant click does, decided from what macOS reports RIGHT NOW. Pure.
// `granted` is true / false / null (null = can't tell).
//
// Rules (a permission the user already granted must not be asked for again):
//   * GRANTED IS FINAL. A grant macOS already reports as granted is never
//     requested again: no prompt, no reset, no pane. (0.8.4 called
//     isTrustedAccessibilityClient(true) and the screen-source query on every
//     click, granted or not.)
//   * Not granted: clear Neo's own row for that service first (`reset`), then
//     ask. A row left by an older build is the usual reason a switch looks ON
//     in System Settings while macOS says no: while it exists,
//     macOS shows NO prompt and the Grant button did nothing. Clearing it
//     makes the request show macOS's real prompt.
//   * Can't tell (null): ask, but never reset; a reset could remove a grant
//     that works.
//   * login_item has no TCC row: just turn it on.
// Returns { request: bool, reset: <TCC service>|null, pane: bool }.
function grantPlan(key, granted) {
  if (!Object.prototype.hasOwnProperty.call(PANES, key)) {
    return { request: false, reset: null, pane: false };
  }
  if (key === 'login_item') return { request: true, reset: null, pane: false };
  if (granted === true) return { request: false, reset: null, pane: false };
  return {
    request: true,
    reset: granted === false ? (TCC_SERVICES[key] || null) : null,
    pane: true
  };
}

// What macOS says about one grant, WITHOUT prompting. true / false / null.
function currentGrant(key, env) {
  try {
    if (key === 'accessibility') return !!env.isTrustedAccessibilityClient(false);
    if (key === 'screen') {
      const m = mediaStatus(env.getMediaAccessStatus('screen'));
      return m === 'granted' ? true : m === 'unknown' ? null : false;
    }
    if (key === 'full_disk') {
      const f = probeFullDisk(env);
      return f === 'granted' ? true : f === 'denied' ? false : null;
    }
    if (key === 'automation_messages') {
      const a = env.automationMessages ? env.automationMessages() : null;
      return a === 'granted' ? true : a === 'denied' ? false : null;
    }
  } catch (_e) {
    return null;
  }
  return null;
}

// The one place Neo ASKS (0.8.4) — only ever from a person's click (the tray
// checklist, or the web app's Grant button via neo://setup?item=<key>), and
// only for a grant macOS does not already report as granted (grantPlan).
// macOS lists an app under Accessibility / Screen Recording only after that
// app has asked, so opening the pane alone showed an empty list with
// nothing to switch on. So each grant first makes the request
// that puts Neo in the list, then opens the pane:
//   accessibility       isTrustedAccessibilityClient(true): macOS's own
//                       "Neo would like to control this computer" prompt
//   screen              a screen-source query: macOS's Screen Recording prompt
//   automation_messages one harmless Apple Event to Messages: the Automation prompt
//   full_disk           macOS has NO prompt for this one, so Neo is shown in
//                       Finder beside the pane: drag it into the list, or + it
//   login_item          no prompt needed: just turned on (and remembered)
// Returns {key, granted, pane, revealed, reset}. Never throws.
async function requestGrant(key, env) {
  const out = { key, granted: null, pane: paneFor(key), revealed: false, reset: null };
  if (!out.pane) return Object.assign(out, { error: 'unknown item' });
  const before = key === 'login_item' ? null : currentGrant(key, env);
  const plan = grantPlan(key, before);
  if (!plan.request) {
    // Already granted: nothing to ask, nothing to open.
    out.granted = true;
    return out;
  }
  if (plan.reset && env.resetTcc) {
    try {
      out.reset = (await env.resetTcc(plan.reset)) ? plan.reset : null;
    } catch (e) {
      out.resetError = String((e && e.message) || e);
    }
  }
  try {
    if (key === 'accessibility') {
      out.granted = !!env.isTrustedAccessibilityClient(true);
    } else if (key === 'screen') {
      if (env.requestScreen) await env.requestScreen();
      out.granted = mediaStatus(env.getMediaAccessStatus('screen')) === 'granted';
    } else if (key === 'automation_messages') {
      if (env.pokeMessages) out.granted = !!(await env.pokeMessages());
    } else if (key === 'full_disk') {
      out.granted = probeFullDisk(env) === 'granted';
      if (!out.granted && env.revealApp) {
        env.revealApp();
        out.revealed = true;
      }
    } else if (key === 'login_item') {
      if (env.setLoginItem) env.setLoginItem(true);
      out.granted = true;
    }
  } catch (e) {
    /* the pane still opens: the person can always switch it on there */
    out.requestError = String((e && e.message) || e);
  }
  // Granted by the request itself (or nothing to switch on): no pane to wade through.
  if (plan.pane && out.granted !== true && env.openExternal) {
    try { await env.openExternal(out.pane); } catch (e) { out.paneError = String((e && e.message) || e); }
  }
  return out;
}

// The .app bundle this process runs from (…/Neo.app/Contents/MacOS/Neo).
function bundlePath(exe) {
  const s = String(exe || '');
  const i = s.indexOf('.app/');
  return i > 0 ? s.slice(0, i + 4) : null;
}

// The running bundle's CFBundleIdentifier (from its Info.plist), or null.
function bundleIdOf(exe) {
  const b = bundlePath(exe);
  if (!b) return null;
  try {
    return require('./bundle').plistBundleId(
      require('fs').readFileSync(path.join(b, 'Contents', 'Info.plist'), 'utf8'));
  } catch (_e) {
    return null;
  }
}

function macEnv({ electron, cfg, relay, oldCopies, appVersion }) {
  const fs = require('fs');
  const os = require('os');
  const { app, systemPreferences, shell, desktopCapturer } = electron;
  return {
    platform: process.platform,
    home: os.homedir(),
    appName: app.getName(),
    config: cfg,
    isTrustedAccessibilityClient: (p) => systemPreferences.isTrustedAccessibilityClient(p),
    getMediaAccessStatus: (m) => systemPreferences.getMediaAccessStatus(m),
    getLoginItemSettings: () => app.getLoginItemSettings(),
    readProbe: (p) => {
      const fd = fs.openSync(p, 'r');
      fs.closeSync(fd);
    },
    automationMessages: () => (relay ? relay.automation : null),
    // requestGrant only (a click), never the beat:
    openExternal: (u) => (shell ? shell.openExternal(u) : Promise.resolve()),
    revealApp: () => {
      const b = bundlePath(app.getPath('exe'));
      if (b && shell) shell.showItemInFolder(b);
    },
    requestScreen: () => (desktopCapturer
      ? desktopCapturer.getSources({ types: ['screen'], thumbnailSize: { width: 1, height: 1 } })
        .catch(() => null)
      : Promise.resolve(null)),
    pokeMessages: () => new Promise((resolve) => {
      require('child_process').execFile('osascript',
        ['-e', 'tell application "Messages" to get name'], { timeout: 60000 },
        (err) => resolve(!err));
    }),
    setLoginItem: (on) => app.setLoginItemSettings({ openAtLogin: !!on }),
    // Clear THIS app's own row for one TCC service (a Grant click on an item
    // macOS reports as not granted; see grantPlan). Resolves true on success.
    // A failure is reported, never fatal: the request and the pane still run.
    resetTcc: (service) => new Promise((resolve, reject) => {
      const id = bundleIdOf(app.getPath('exe'));
      if (!id) { reject(new Error('no bundle id to reset')); return; }
      require('child_process').execFile('/usr/bin/tccutil', ['reset', service, id],
        { timeout: 15000 }, (err, _so, se) => {
          if (err) reject(new Error('tccutil reset ' + service + ': ' + String(se || err.message).trim()));
          else resolve(true);
        });
    }),
    // Bundles + launch agents only (downloads are clutter, not a second app
    // running), and NO loginItemPaths: asking System Events would raise an
    // Automation prompt from a background beat.
    countOldCopies: async () => {
      const view = Object.assign(oldCopies.macView({ appVersion }), { loginItemPaths: undefined });
      const items = await oldCopies.detect(view);
      return items.filter((i) => i.kind === 'app' || i.kind === 'launchagent').length;
    }
  };
}

module.exports = {
  TCC_TTL_MS,
  OLD_COPIES_TTL_MS,
  PANES,
  ITEMS,
  SetupCheck,
  checklist,
  missingCount,
  paneFor,
  requestGrant,
  grantPlan,
  currentGrant,
  TCC_SERVICES,
  bundlePath,
  bundleIdOf,
  probeFullDisk,
  shouldEnsureLoginItem,
  loginItemDecision,
  macEnv
};
