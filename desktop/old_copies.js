'use strict';
// Old copies of Neo / Echo on this Mac.
//
// People who had the old "Echo" desktop app, or an interim Neo build, ended up
// with several copies. An old copy can open the wrong server and keeps itself
// running at login, and getting rid of it by hand meant quitting it, removing
// its login item, dragging bundles out of two Applications folders and
// cleaning archives out of Downloads. Neo now finds those copies, asks, and
// removes only what the person ticked.
//
// This module is PURE: everything that touches the machine comes in through
// an injected `view` (detection) or `ops` (removal), so the rules below are
// tested with fakes. macView()/macOps() at the bottom are the real ones.
//
// Safety rules, each one tested:
//   * macOS only. Every other platform gets [] and touches nothing.
//   * Only bundles whose Info.plist CFBundleIdentifier is one of OLD_IDS
//     count. A different app that happens to be called Echo.app is ignored.
//   * A file known only by its NAME (every download) is listed unticked and
//     says so: someone else's Echo-*.zip must not go because of a default.
//   * The copy that is running right now is never listed.
//   * Removal only acts on items detection produced, chosen by id. The
//     renderer never hands us a path.
//   * Every path is re-checked at removal: top level of an allowed folder
//     (/Applications, ~/Applications, ~/Downloads, ~/Library/LaunchAgents),
//     realpath included, so ../ tricks and symlinks out are refused.
//     ~/.neo-desktop and ~/.echo-desktop (this app's own config) are never touched.
//   * Files go to the Trash (reversible). There is no delete path at all.
const path = require('path');

const OLD_IDS = ['com.nucleos.echo.desktop', 'com.neo.desktop'];
const LAUNCH_AGENT_MARK = 'com.nucleos.echo';
const NAME_ONLY = 'matched by file name only, check before removing';
const DOWNLOAD_PATTERNS = [
  /^Neo-mac-.*\.tgz$/i,
  /^Neo2-mac-.*\.tgz$/i,
  /^Echo-.*\.(dmg|zip)$/i,
  /^Neo-.*\.(zip|dmg)$/i
];

function allowedRoots(home) {
  return [
    '/Applications',
    path.join(home, 'Applications'),
    path.join(home, 'Downloads'),
    path.join(home, 'Library', 'LaunchAgents')
  ];
}

// The .app bundle that contains an executable path, or ''.
function bundleOf(p) {
  const parts = String(p || '').split('/');
  for (let i = 0; i < parts.length; i++) {
    if (parts[i].endsWith('.app')) return parts.slice(0, i + 1).join('/') || '';
  }
  return '';
}

// Compare dotted versions; non-numeric parts count as 0.
function cmpVersion(a, b) {
  const pa = String(a || '').split('.').map((x) => parseInt(x, 10) || 0);
  const pb = String(b || '').split('.').map((x) => parseInt(x, 10) || 0);
  for (let i = 0; i < Math.max(pa.length, pb.length); i++) {
    const d = (pa[i] || 0) - (pb[i] || 0);
    if (d) return d < 0 ? -1 : 1;
  }
  return 0;
}

async function safeReal(view, p) {
  try {
    return await view.realpath(p);
  } catch (_e) {
    return p;
  }
}

async function listDir(view, dir) {
  try {
    return (await view.listDir(dir)) || [];
  } catch (_e) {
    return [];
  }
}

// Running processes whose executable lives inside `bundle`.
function processesIn(procs, bundle) {
  const prefix = bundle + '/';
  return (procs || []).filter((p) => String(p.command || '').startsWith(prefix));
}

// The bundle's root processes: inside it, with a parent that is not.
function mainPids(procs, bundle) {
  const inside = processesIn(procs, bundle);
  const ids = new Set(inside.map((p) => p.pid));
  return inside.filter((p) => !ids.has(p.ppid)).map((p) => p.pid);
}

/**
 * Find old copies. Returns a list of items:
 *   { id, kind: 'app'|'download'|'launchagent', name, version, path,
 *     location, running, pids, checked, note }
 */
async function detect(view) {
  if (!view || view.platform !== 'darwin') return [];
  const home = view.home;
  const items = [];
  const running = await safeReal(view, bundleOf(view.execPath));
  const runningVersion = view.appVersion || '';
  const translocated = running.includes('/AppTranslocation/');
  let procs = [];
  try {
    procs = (await view.processes()) || [];
  } catch (_e) {
    procs = [];
  }

  // 1. App bundles: both Applications folders, plus ~/Downloads (interim
  //    builds unzipped in place). Top level only.
  const appDirs = ['/Applications', path.join(home, 'Applications'), path.join(home, 'Downloads')];
  for (const dir of appDirs) {
    for (const name of await listDir(view, dir)) {
      if (!name.endsWith('.app')) continue;
      const p = path.join(dir, name);
      let info = null;
      try {
        info = await view.readBundleInfo(p);
      } catch (_e) {
        info = null;
      }
      if (!info || !OLD_IDS.includes(info.id)) continue;
      const real = await safeReal(view, p);
      if (running && real === running) continue; // this copy
      // Opened straight from Downloads, macOS runs the app from a hidden
      // "AppTranslocation" copy, so its path no longer matches the bundle it
      // came from. Never offer a Neo of the very same version then: it may
      // be the one in use.
      if (translocated && info.id === 'com.neo.desktop' &&
          cmpVersion(info.version, runningVersion) === 0) continue;
      const runningProcs = processesIn(procs, real).concat(real === p ? [] : processesIn(procs, p));
      const newer = info.id === 'com.neo.desktop' && runningVersion &&
        info.version && cmpVersion(info.version, runningVersion) > 0;
      items.push({
        id: 'app:' + p,
        kind: 'app',
        name: name.replace(/\.app$/, ''),
        version: info.version || '',
        path: p,
        location: dir,
        running: runningProcs.length > 0,
        pids: mainPids(procs, real).concat(real === p ? [] : mainPids(procs, p)),
        // A NEWER Neo than the one running is listed but not pre-ticked:
        // removing it would leave the person on the older build.
        checked: !newer,
        note: newer ? 'newer than this one' : ''
      });
    }
  }

  // 2. Downloaded installers/archives in ~/Downloads, top level only.
  const dl = path.join(home, 'Downloads');
  for (const name of await listDir(view, dl)) {
    if (!DOWNLOAD_PATTERNS.some((re) => re.test(name))) continue;
    const p = path.join(dl, name);
    if (running && (running === p || running.startsWith(p + '/'))) continue;
    items.push({
      id: 'download:' + p,
      kind: 'download',
      name,
      version: '',
      path: p,
      location: dl,
      running: false,
      pids: [],
      // Nothing but the file name says this is ours, so the person ticks it.
      checked: false,
      note: NAME_ONLY
    });
  }

  // 3. LaunchAgents the old app left behind (label carries com.nucleos.echo).
  const la = path.join(home, 'Library', 'LaunchAgents');
  for (const name of await listDir(view, la)) {
    if (!name.endsWith('.plist')) continue;
    const p = path.join(la, name);
    let label = '';
    try {
      label = (await view.readLaunchAgentLabel(p)) || '';
    } catch (_e) {
      label = '';
    }
    const byLabel = label.includes(LAUNCH_AGENT_MARK);
    if (!byLabel && !name.includes(LAUNCH_AGENT_MARK)) continue;
    items.push({
      id: 'launchagent:' + p,
      kind: 'launchagent',
      name: 'Login helper for the old Echo app',
      label: label || name,
      version: '',
      path: p,
      location: la,
      running: false,
      pids: [],
      checked: byLabel,
      note: byLabel ? '' : NAME_ONLY
    });
  }

  // 4. Login items: mark apps that open at login. Asked only when there is an
  //    app to remove, because reading them can raise a macOS permission
  //    prompt; a denial just means we don't know (null).
  if (items.some((i) => i.kind === 'app') && view.loginItemPaths) {
    let paths = null;
    try {
      paths = await view.loginItemPaths();
    } catch (_e) {
      paths = null;
    }
    if (Array.isArray(paths)) {
      const set = new Set(paths.map((x) => String(x).replace(/\/$/, '')));
      for (const it of items) if (it.kind === 'app' && set.has(it.path)) it.loginItem = true;
    }
  }
  return items;
}

// ---------------------------------------------------------------- removal

/**
 * Is `p` something removal may touch? Top level of an allowed folder, both
 * as written and after resolving symlinks, never this app's own config dir
 * and never the running bundle.
 */
async function pathAllowed(p, ops) {
  if (typeof p !== 'string' || !path.isAbsolute(p)) return 'not an absolute path';
  if (path.normalize(p) !== p || p.split('/').includes('..')) return 'path is not plain';
  const home = ops.home;
  const roots = allowedRoots(home);
  // Both names: an install from before the rename still lives in ~/.echo-desktop.
  const configDirs = ['.neo-desktop', '.echo-desktop'].map((n) => path.join(home, n));
  const isConfig = (q) => configDirs.some((d) => q === d || q.startsWith(d + '/'));
  if (isConfig(p)) return "Neo's own settings are never removed";
  if (!roots.includes(path.dirname(p))) return 'not in a folder Neo cleans up';
  let real;
  try {
    real = await ops.realpath(p);
  } catch (e) {
    return 'not found';
  }
  const realRoots = [];
  for (const r of roots) {
    try {
      realRoots.push(await ops.realpath(r));
    } catch (_e) {
      realRoots.push(r);
    }
  }
  if (!realRoots.includes(path.dirname(real)) && !roots.includes(path.dirname(real))) {
    return 'it points outside the folders Neo cleans up';
  }
  if (isConfig(real)) return "Neo's own settings are never removed";
  const running = await safeReal(ops, bundleOf(ops.execPath));
  if (running && (real === running || running.startsWith(real + '/'))) return 'this is the copy you are using';
  return '';
}

function descendants(procs, rootPid) {
  const out = [rootPid];
  for (let i = 0; i < out.length; i++) {
    for (const p of procs || []) if (p.ppid === out[i] && !out.includes(p.pid)) out.push(p.pid);
  }
  return out;
}

async function quitBundle(item, ops) {
  const procs = (await ops.processes()) || [];
  const real = await safeReal(ops, item.path);
  const roots = Array.from(new Set(mainPids(procs, item.path).concat(mainPids(procs, real))));
  if (!roots.length) return;
  const self = ops.selfPid;
  const targets = roots.filter((pid) => pid !== self && pid > 1);
  for (const pid of targets) {
    try { ops.kill(pid, 'SIGTERM'); } catch (_e) { /* already gone */ }
  }
  const deadline = (ops.now ? ops.now() : Date.now()) + (ops.graceMs == null ? 5000 : ops.graceMs);
  while (targets.some((pid) => ops.isAlive(pid)) && (ops.now ? ops.now() : Date.now()) < deadline) {
    await ops.sleep(250);
  }
  for (const pid of targets) {
    if (!ops.isAlive(pid)) continue;
    for (const p of descendants(procs, pid)) {
      if (p === self || p <= 1) continue;
      try { ops.kill(p, 'SIGKILL'); } catch (_e) { /* gone */ }
    }
  }
}

/**
 * Remove the items whose id is in `selectedIds`. `items` is what detect()
 * returned (kept in the main process). Returns one result per selected item:
 *   { id, name, path, ok, message, canReveal }
 */
async function removeSelected(items, selectedIds, ops) {
  const results = [];
  if (!ops || ops.platform !== 'darwin') return results;
  const wanted = new Set(Array.isArray(selectedIds) ? selectedIds : []);
  for (const item of items || []) {
    if (!wanted.has(item.id)) continue;
    const res = { id: item.id, name: item.name, path: item.path, ok: false, message: '', canReveal: false };
    results.push(res);
    const why = await pathAllowed(item.path, ops);
    if (why) {
      res.message = "Couldn't remove: " + why;
      continue;
    }
    try {
      if (item.kind === 'app') await quitBundle(item, ops);
      if (item.kind === 'launchagent' && ops.unloadLaunchAgent) {
        try { await ops.unloadLaunchAgent(item.path); } catch (_e) { /* not loaded */ }
      }
      await ops.trash(item.path);
      res.ok = true;
      res.message = 'Removed (in Trash)';
      if (item.kind === 'app' && ops.removeLoginItem) {
        try { await ops.removeLoginItem(item.path); } catch (_e) { /* none, or not allowed */ }
      }
    } catch (e) {
      // Plain words, whatever the OS said: the usual cause is that macOS
      // would not let Neo move something out of /Applications.
      res.message = "Couldn't remove: macOS did not let Neo move it to the Trash. " +
        'Use Show in Finder and drag it to the Trash.';
      res.detail = String((e && e.message) || e || '');
      res.canReveal = true;
    }
  }
  return results;
}

// ------------------------------------------------------------- real macOS

function run(cmd, args, timeoutMs) {
  const { execFile } = require('child_process');
  return new Promise((resolve, reject) => {
    execFile(cmd, args, { timeout: timeoutMs || 10000, maxBuffer: 4 * 1024 * 1024 }, (err, stdout) => {
      if (err) reject(err);
      else resolve(String(stdout || ''));
    });
  });
}

async function plistKey(file, key) {
  try {
    return (await run('/usr/bin/plutil', ['-extract', key, 'raw', '-o', '-', file])).trim();
  } catch (_e) {
    return '';
  }
}

async function psList() {
  const out = await run('/bin/ps', ['-axww', '-o', 'pid=,ppid=,comm=']);
  return out.split('\n').map((l) => {
    const m = l.match(/^\s*(\d+)\s+(\d+)\s+(.*)$/);
    return m ? { pid: Number(m[1]), ppid: Number(m[2]), command: m[3] } : null;
  }).filter(Boolean);
}

function macView({ execPath, appVersion } = {}) {
  const fs = require('fs');
  const os = require('os');
  return {
    platform: process.platform,
    home: os.homedir(),
    execPath: execPath || process.execPath,
    appVersion: appVersion || '',
    listDir: async (d) => fs.promises.readdir(d),
    realpath: async (p) => fs.promises.realpath(p),
    // Reads Info.plist with plutil. The found app is never executed.
    readBundleInfo: async (p) => {
      const plist = path.join(p, 'Contents', 'Info.plist');
      if (!fs.existsSync(plist)) return null;
      return {
        id: await plistKey(plist, 'CFBundleIdentifier'),
        version: await plistKey(plist, 'CFBundleShortVersionString')
      };
    },
    readLaunchAgentLabel: async (p) => plistKey(p, 'Label'),
    processes: psList,
    loginItemPaths: async () => {
      try {
        const out = await run('/usr/bin/osascript', ['-e',
          'tell application "System Events" to get the path of every login item'], 8000);
        return out.trim() ? out.trim().split(/,\s*/) : [];
      } catch (_e) {
        return null; // permission denied or System Events unavailable
      }
    }
  };
}

function macOps({ execPath, trashItem } = {}) {
  const fs = require('fs');
  const os = require('os');
  return {
    platform: process.platform,
    home: os.homedir(),
    execPath: execPath || process.execPath,
    selfPid: process.pid,
    realpath: async (p) => fs.promises.realpath(p),
    processes: psList,
    kill: (pid, sig) => process.kill(pid, sig),
    isAlive: (pid) => {
      try { process.kill(pid, 0); return true; } catch (_e) { return false; }
    },
    sleep: (ms) => new Promise((r) => setTimeout(r, ms)),
    trash: (p) => trashItem(p),
    unloadLaunchAgent: async (p) => {
      const uid = typeof process.getuid === 'function' ? process.getuid() : '';
      await run('/bin/launchctl', ['bootout', 'gui/' + uid, p], 8000);
    },
    // Deletes only login items whose path is exactly the removed bundle.
    removeLoginItem: async (bundlePath) => {
      const script = [
        'on run argv',
        '  set target to item 1 of argv',
        '  tell application "System Events"',
        '    repeat with li in (every login item)',
        '      if (path of li) is target or (path of li) is (target & "/") then delete li',
        '    end repeat',
        '  end tell',
        'end run'
      ].join('\n');
      await run('/usr/bin/osascript', ['-e', script, bundlePath], 8000);
    }
  };
}

module.exports = {
  OLD_IDS,
  DOWNLOAD_PATTERNS,
  allowedRoots,
  bundleOf,
  cmpVersion,
  detect,
  pathAllowed,
  removeSelected,
  macView,
  macOps
};
