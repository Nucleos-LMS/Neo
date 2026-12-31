'use strict';
// Neo Desktop — Electron main process.
//
// One app, two jobs:
//   (a) It IS the Neo experience — a thin native shell around the live PWA
//       at <this install's server>/app/ (server.js decides which server).
//   (b) It runs the automation bridge (bridge.js): a local Chrome that Neo's
//       server drives over an outbound tunnel for browser automations on the
//       user's own connection.

const {
  app,
  BrowserWindow,
  Tray,
  Menu,
  shell,
  ipcMain,
  nativeImage,
  dialog,
  systemPreferences,
  desktopCapturer,
  powerSaveBlocker,
  session
} = require('electron');
const path = require('path');

const config = require('./config');
// Before anything reads userData (the single-instance lock, the window's
// session): an install from before the package rename keeps its folder.
app.setPath('userData', config.resolveUserDataDir(app.getPath('appData')));
const { Bridge } = require('./bridge');
const { KeepAwake, macWake } = require('./keep_awake');
const { IMessageRelay } = require('./imessage');
const { TerminalRunner } = require('./terminal');
let terminalRunner = null;
const pairing = require('./pairing');
const updater = require('./updater');
const trayIcon = require('./tray_icon');
const server = require('./server');
const deeplink = require('./deeplink');
const { fromWindow, stayOnOwnPage } = require('./own_window');
const oldCopies = require('./old_copies');
const setupCheck = require('./setup_check');
const { openExternalSafe, openSetupHelp, lockToOwnPage } = require('./external_url');
const windowRules = require('./window_rules');

// No hostname here: the server origin comes from config / the publish stamp
// (server.js). Origins the window treats as "the app" — the configured server,
// plus any origin that server 301-moved its pages to (echo.<org> -> neo.<org>).
const trustedOrigins = new Set();
const openedWindows = new Set(); // the ones a page opened (window_rules.js guard)
function serverOrigin() {
  const b = server.base();
  if (b) trustedOrigins.add(b);
  return b;
}

// Shown instead of the app when this install was never told its server.
const ownPage = (title, text) =>
  'data:text/html;charset=utf-8,' +
  encodeURIComponent(
    `<!doctype html><meta charset="utf-8"><title>${title}</title>` +
      '<body style="font:15px -apple-system,Segoe UI,sans-serif;background:#0A1A2F;color:#e6edf6;' +
      'display:flex;align-items:center;justify-content:center;height:100vh;margin:0">' +
      `<div style="max-width:420px;text-align:center"><h2>${title}</h2>` +
      `<p>${text}</p></div></body>`
  );
const NO_SERVER_PAGE = ownPage('Connect to your server',
  'This app does not know which server to use yet. Enter your organization\'s ' +
  'address (for example https://neo.example.org) in the Settings window, then Save.');
// Shown while the person is asked about a server that moved, and after a "no".
const SERVER_MOVED_PAGE = ownPage('Your Neo has a new address',
  'Nothing opens there until you agree. If you said no, ask the person who runs your Neo ' +
  'whether the new address is right, then enter it in Settings.');

let mainWindow = null;
let settingsWindow = null;
let whichWindow = null;
let oldCopiesWindow = null;
let oldCopiesItems = [];
let tray = null;
let bridge = null;
let imessageRelay = null;
let setup = null; // setupCheck.SetupCheck, made in wireIMessage()
let lastStatus = { online: false, running: false };
let imessageStatus = { running: false, supported: false, lastError: null };

function createMainWindow() {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.show();
    mainWindow.focus();
    return;
  }
  mainWindow = new BrowserWindow({
    width: 1200,
    height: 820,
    minWidth: 380,
    minHeight: 560,
    title: server.windowTitle(serverOrigin()),
    backgroundColor: '#0A1A2F',
    // Frameless (mac): the PWA's own chrome runs to the very top — no native
    // gray title-bar band. The SPA detects Electron+mac and renders a slim
    // draggable strip for the traffic lights (html.electron-mac in the PWA).
    titleBarStyle: process.platform === 'darwin' ? 'hiddenInset' : 'default',
    trafficLightPosition: { x: 14, y: 10 },
    webPreferences: {
      // The PWA is remote content; keep it sandboxed with no Node access.
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: true,
      // window.echo.thisDevice() only (app_preload.js): the setup card's
      // way to know which paired Mac it is on.
      preload: path.join(__dirname, 'app_preload.js')
    }
  });

  // Keep "Neo — <host>" rather than the page's <title>: the host is how a
  // person tells which instance this window belongs to.
  mainWindow.on('page-title-updated', (e) => {
    e.preventDefault();
    let origin = '';
    try { origin = new URL(mainWindow.webContents.getURL()).origin; } catch (_e) { origin = ''; }
    mainWindow.setTitle(server.windowTitle(origin.startsWith('http') ? origin : serverOrigin()));
  });

  const startOrigin = serverOrigin();
  if (startOrigin) {
    mainWindow.loadURL(startOrigin + '/app/');
  } else {
    // No server yet (a download from the web, not the installer): ask which
    // Neo, instead of guessing a host. A neo://connect link
    // opened meanwhile answers the same question.
    mainWindow.loadURL(NO_SERVER_PAGE);
    createWhichWindow();
  }

  // A server that moved hosts 301s its PAGES to the new origin (the old host
  // keeps serving the API, so the bridge is unaffected). The rename this build
  // knows (server.renamedTwin) is followed; any other new address is asked
  // about like a neo://connect link, which also drops this computer's token.
  let asked = '';
  mainWindow.webContents.on('did-start-navigation', (e) => {
    if (e.isMainFrame && !e.isSameDocument) asked = e.url;
  });
  mainWindow.webContents.on('did-redirect-navigation', (e) => {
    if (!e.isMainFrame) return;
    const from = asked;
    asked = ''; // the next hop is not Neo's answer any more
    const to = windowRules.movedServer(from, e.url, trustedOrigins);
    if (!to) return;
    if (server.renamedTwin(new URL(from).origin, to) === to) {
      trustedOrigins.add(to);
      server.adopt(to);
    } else {
      mainWindow.loadURL(SERVER_MOVED_PAGE); // not the new page, not even after a "no"
      openDeepLink('neo://connect?server=' + encodeURIComponent(to));
    }
  });

  // Neo's own pages, and a sign-in that began on one, stay in the app;
  // everything else opens in the system browser (window_rules.js says why).
  windowRules.guard(mainWindow, {
    trusted: trustedOrigins,
    opened: openedWindows,
    openExternal: (url) => openExternalSafe(shell, url),
    over: (win, child) => {
      if (child) win.close();
      else if (serverOrigin()) win.loadURL(serverOrigin() + '/app/');
    }
  });

  mainWindow.on('closed', () => {
    mainWindow = null;
  });
}

function createSettingsWindow() {
  if (settingsWindow && !settingsWindow.isDestroyed()) {
    settingsWindow.show();
    settingsWindow.focus();
    return;
  }
  settingsWindow = new BrowserWindow({
    width: 560,
    height: 620,
    title: 'Neo — Settings',
    resizable: true,
    minimizable: false,
    maximizable: false,
    parent: mainWindow && !mainWindow.isDestroyed() ? mainWindow : undefined,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false // preload needs Node to reach config.js
    }
  });
  settingsWindow.setMenuBarVisibility(false);
  stayOnOwnPage(settingsWindow);
  settingsWindow.loadFile(path.join(__dirname, 'settings.html'));
  settingsWindow.on('closed', () => {
    settingsWindow = null;
  });
}

// ---- "Which Neo?" + neo://connect ----------------------------
function createWhichWindow() {
  if (whichWindow && !whichWindow.isDestroyed()) {
    whichWindow.show();
    whichWindow.focus();
    return;
  }
  whichWindow = new BrowserWindow({
    width: 480,
    height: 400,
    title: 'Which Neo?',
    resizable: false,
    minimizable: false,
    maximizable: false,
    parent: mainWindow && !mainWindow.isDestroyed() ? mainWindow : undefined,
    webPreferences: {
      preload: path.join(__dirname, 'which_preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true
    }
  });
  whichWindow.setMenuBarVisibility(false);
  stayOnOwnPage(whichWindow);
  lockToOwnPage(whichWindow.webContents, shell);     // after it: this one lets the help link out
  whichWindow.loadFile(path.join(__dirname, 'which.html'));
  whichWindow.on('closed', () => {
    whichWindow = null;
  });
}

// The app is now pointed at ``origin``: show it, and when the server changed,
// drop everything tied to the old one and pair with the new one.
function connectedTo(origin, changed) {
  if (changed) {
    trustedOrigins.clear();
    for (const win of [...openedWindows]) win.destroy(); // close() a page can refuse
  }
  trustedOrigins.add(origin);
  if (whichWindow && !whichWindow.isDestroyed()) whichWindow.close();
  if (!mainWindow || mainWindow.isDestroyed()) {
    createMainWindow();
  } else {
    mainWindow.setTitle(server.windowTitle(origin));
    mainWindow.loadURL(origin + '/app/');
    mainWindow.show();
    mainWindow.focus();
  }
  if (changed) repairWithServer();
}

let stopPairing = null;
function repairWithServer() {
  // The old token is already gone from config (deeplink.applyServer); stop
  // what ran on it, then pair with the new server once the person is
  // signed in there (pairing retries every 20s until they are).
  try { if (imessageRelay) imessageRelay.stop(); } catch (_e) { /* ignore */ }
  if (bridge && bridge.running) bridge.stop().catch(() => {});
  if (stopPairing) stopPairing();
  stopPairing = pairing.ensurePaired(() => {
    stopPairing = null;
    if (!bridge) return;
    bridge.startPresence();
    if (config.shouldStartBridge()) {
      bridge.start().catch((e) => console.log('[bridge] start failed:', e.message));
    }
    if (imessageRelay) imessageRelay.start();
  }, (line) => console.log('[echo]', line));
}

async function confirmConnect({ host, currentHost }) {
  const detail = currentHost && currentHost !== host
    ? `This computer is connected to ${currentHost} now. Neo will switch to ${host} and pair this computer with it.`
    : `Neo will open ${host} and pair this computer with it.`;
  const opts = {
    type: 'question',
    buttons: ['Connect', 'Cancel'],
    defaultId: 0,
    cancelId: 1,
    message: `Connect Neo to ${host}?`,
    detail
  };
  const parent = mainWindow && !mainWindow.isDestroyed() ? mainWindow : null;
  const r = parent ? await dialog.showMessageBox(parent, opts) : await dialog.showMessageBox(opts);
  return r.response === 0;
}

// What a page may use of this computer (window_rules.js mayUse). Electron says
// yes to everything unless told otherwise, also to a sign-in's page.
function wirePermissions() {
  const top = (contents) => (contents && !contents.isDestroyed() ? contents.getURL() : '');
  session.defaultSession.setPermissionCheckHandler((contents, permission, origin) =>
    windowRules.mayUse(permission, origin, top(contents), trustedOrigins) === 'yes');
  session.defaultSession.setPermissionRequestHandler((contents, permission, done, details) => {
    const page = (details && details.requestingUrl) || '';
    const may = windowRules.mayUse(permission, page, top(contents), trustedOrigins);
    if (may !== 'ask') return done(may === 'yes');
    let host = '';
    try { host = new URL(page).host; } catch (_e) { host = ''; }
    if (!host) return done(false);
    dialog.showMessageBox({
      type: 'question',
      buttons: ['Open', 'Cancel'],
      defaultId: 1,
      cancelId: 1,
      message: `Let ${host} open another app?`,
      detail: String((details && details.externalURL) || '').slice(0, 200)
    }).then((r) => done(r.response === 0), () => done(false));
    return undefined;
  });
}

let deepLinkBusy = false;
let pendingDeepLink = null;
async function openDeepLink(url) {
  if (!app.isReady()) {
    pendingDeepLink = url;
    return;
  }
  // neo://open and neo://setup?item=<grant> (0.8.4): the web app's "Open
  // Neo" and Grant buttons. Opening the link already launched Neo if it was
  // not running; setup then makes macOS list Neo and opens the pane.
  const act = deeplink.parseAction(url);
  if (act.ok && act.action === 'open') {
    createMainWindow();
    return;
  }
  if (act.ok && act.action === 'setup') {
    grantItem(act.item);
    return;
  }
  if (deepLinkBusy) return; // one confirm dialog at a time
  deepLinkBusy = true;
  try {
    const res = await deeplink.handleConnectUrl(url, {
      config,
      normalize: server.normalize,
      confirm: confirmConnect
    });
    if (res.ok) {
      connectedTo(res.origin, res.changed);
    } else if (res.reason !== 'declined') {
      dialog.showMessageBox({
        type: 'warning',
        message: 'That Neo link could not be used',
        detail: res.reason
      });
    }
  } finally {
    deepLinkBusy = false;
  }
}

// ---- Old copies of Neo / Echo (macOS only) ---------------------
// On the first launch of each version (and from the menu-bar "Find old
// versions…"), look for older Neo or Echo apps, their downloads and login
// leftovers, and ask which to remove. old_copies.js holds every rule; this is
// only the window and the wiring. The renderer sends item ids, never paths.
function oldCopyWhere(item) {
  const home = require('os').homedir();
  if (item.kind === 'launchagent') return 'Opens the old app when you log in';
  if (item.location === '/Applications') return 'In Applications';
  if (item.location === path.join(home, 'Applications')) return 'In the Applications folder in your home folder';
  if (item.location === path.join(home, 'Downloads')) return 'In Downloads';
  return item.location;
}

async function findOldCopies() {
  if (process.platform !== 'darwin') return [];
  try {
    oldCopiesItems = await oldCopies.detect(oldCopies.macView({ appVersion: app.getVersion() }));
  } catch (e) {
    console.log('[echo] old-copies check failed:', e && e.message);
    oldCopiesItems = [];
  }
  return oldCopiesItems;
}

function createOldCopiesWindow() {
  if (oldCopiesWindow && !oldCopiesWindow.isDestroyed()) {
    oldCopiesWindow.show();
    oldCopiesWindow.focus();
    return;
  }
  oldCopiesWindow = new BrowserWindow({
    width: 560,
    height: 520,
    title: 'Other copies of Neo found',
    resizable: true,
    minimizable: false,
    maximizable: false,
    webPreferences: {
      preload: path.join(__dirname, 'old_copies_preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true
    }
  });
  oldCopiesWindow.setMenuBarVisibility(false);
  stayOnOwnPage(oldCopiesWindow);
  oldCopiesWindow.loadFile(path.join(__dirname, 'old_copies.html'));
  oldCopiesWindow.on('closed', () => {
    oldCopiesWindow = null;
  });
}

// Launch check: once per version, unless the person said "Don't ask again".
async function maybeCheckOldCopies() {
  if (process.platform !== 'darwin') return;
  const cfg = config.load();
  if (cfg.oldCopiesDontAsk || cfg.oldCopiesCheckedVersion === app.getVersion()) return;
  const found = await findOldCopies();
  config.save({ oldCopiesCheckedVersion: app.getVersion() });
  if (found.length) createOldCopiesWindow();
}

// Menu: always looks, whatever "Don't ask again" says.
async function checkOldCopiesNow() {
  const found = await findOldCopies();
  if (found.length) {
    createOldCopiesWindow();
  } else {
    dialog.showMessageBox({
      type: 'info',
      message: 'No other copies found',
      detail: 'There are no older Neo or Echo apps on this Mac.'
    });
  }
}

ipcMain.handle('oldcopies:list', fromWindow(() => oldCopiesWindow, () => oldCopiesItems.map((it) => ({
  id: it.id,
  name: it.name,
  version: it.version,
  running: !!it.running,
  checked: it.checked !== false,
  note: [it.note, it.loginItem ? 'opens at login' : ''].filter(Boolean).join(', '),
  where: oldCopyWhere(it)
}))));

ipcMain.handle('oldcopies:remove', fromWindow(() => oldCopiesWindow, async (_evt, ids, dontAsk) => {
  if (dontAsk) config.save({ oldCopiesDontAsk: true });
  const results = await oldCopies.removeSelected(oldCopiesItems, ids,
    oldCopies.macOps({ trashItem: (p) => shell.trashItem(p) }));
  return results.map((r) => ({ id: r.id, ok: r.ok, message: r.message, canReveal: r.canReveal }));
}));

ipcMain.handle('oldcopies:notnow', fromWindow(() => oldCopiesWindow, (_evt, dontAsk) => {
  if (dontAsk) config.save({ oldCopiesDontAsk: true });
  if (oldCopiesWindow && !oldCopiesWindow.isDestroyed()) oldCopiesWindow.close();
  return true;
}));

ipcMain.handle('oldcopies:reveal', fromWindow(() => oldCopiesWindow, (_evt, id) => {
  const it = oldCopiesItems.find((i) => i.id === id);
  if (it) shell.showItemInFolder(it.path);
  return !!it;
}));

ipcMain.handle('which:connect', fromWindow(() => whichWindow, (_evt, address) => {
  const res = deeplink.connectTyped(address, { config, normalize: server.normalize });
  if (res.ok) connectedTo(res.origin, res.changed);
  return res;
}));

ipcMain.handle('which:setup-help', fromWindow(() => whichWindow, () => openSetupHelp(shell)));

// macOS delivers neo:// links as an event (to the running app, or at launch
// before 'ready', hence registered here at load time).
app.on('open-url', (event, url) => {
  event.preventDefault();
  openDeepLink(url);
});

// Windows/Linux deliver them on the command line. A launch carrying a link
// while Neo is already running hands it over and exits; every OTHER launch
// behaves exactly as before (the lock is not used to refuse normal starts:
// the updater relaunches the app while the old one is still exiting).
const launchLink = deeplink.findDeepLink(process.argv);
const gotLock = app.requestSingleInstanceLock();
if (!gotLock && launchLink) {
  app.quit();
} else {
  app.on('second-instance', (_e, argv) => {
    const link = deeplink.findDeepLink(argv);
    if (link) openDeepLink(link);
    else if (mainWindow && !mainWindow.isDestroyed()) { mainWindow.show(); mainWindow.focus(); }
  });
  if (launchLink) pendingDeepLink = launchLink;
}

function registerProtocol() {
  try {
    if (process.defaultApp) {
      // `electron .` in development: register the dev binary + this app.
      if (process.argv.length >= 2) {
        app.setAsDefaultProtocolClient(deeplink.PROTOCOL, process.execPath,
          [path.resolve(process.argv[1])]);
      }
    } else {
      app.setAsDefaultProtocolClient(deeplink.PROTOCOL);
    }
  } catch (e) {
    console.log('[echo] could not register neo:// :', e.message);
  }
}

// The tray glyph: the Neo mark at 16pt, shipped as generated PNG pixels
// (tray_icon.js). Green = online idle, blue = Neo is driving the browser,
// and neutral = bridge off.
//
// It is a PNG and not an SVG data URL because nativeImage decodes PNG/JPEG
// ONLY — an SVG one returns an empty 0x0 image and the menu-bar item renders
// with no icon, i.e. invisible and unclickable (the whole tray
// menu had been unreachable since 0.4.0, so nobody could open Settings or
// Check for updates). We encode at 2x and hand it over with scaleFactor 2 so
// it stays crisp on Retina.
//
// The IDLE state is a macOS template image: the system draws it from the
// alpha channel in the menu bar's own foreground colour, so it stays legible
// on a light menu bar, a dark one, and while the menu is open and inverted —
// which a fixed grey does not (the old grey dot washed out on Avery's light
// menu bar). The two ACTIVE states opt out of template mode
// precisely because their colour is the status.
function trayImage(online, inUse) {
  const color = inUse ? '#3b82f6' : online ? '#22c55e' : '#6b7280';
  const img = nativeImage.createFromBuffer(trayIcon.echoPng(color, 32), {
    scaleFactor: 2
  });
  if (process.platform === 'darwin') img.setTemplateImage(!online && !inUse);
  return img;
}

function buildTrayMenu() {
  const s = lastStatus;
  const statusLabel = s.inUse
    ? 'Browser bridge: Neo is using it now'
    : s.online
    ? 'Browser bridge: online (idle, hidden)'
    : s.running
    ? 'Browser bridge: starting…'
    : 'Browser bridge: offline';
  const im = imessageStatus;
  const imLabel = !im.supported
    ? null
    : im.lastError
    ? '⚠ iMessage: ' + im.lastError
    : im.running
    ? 'iMessage relay: on'
    : 'iMessage relay: off';
  const template = [
    { label: statusLabel, enabled: false },
    s.lastError ? { label: '⚠ ' + s.lastError, enabled: false } : null,
    imLabel ? { label: imLabel, enabled: false } : null,
    im.supported
      ? {
          label: im.running ? 'Stop iMessage relay' : 'Start iMessage relay',
          click: () => (im.running ? imessageRelay.stop() : imessageRelay.start())
        }
      : null,
    { type: 'separator' },
    {
      label: s.running ? 'Stop browser bridge' : 'Start browser bridge',
      click: () => toggleBridge()
    },
    s.running
      ? {
          label: 'Open bridge browser',
          click: () => bridge.openWindow()
        }
      : null,
    { label: 'Open Neo', click: () => createMainWindow() },
    ...setupMenuItems(),
    { label: 'Settings', click: () => createSettingsWindow() },
    process.platform === 'darwin'
      ? { label: 'Find old versions…', click: () => checkOldCopiesNow() }
      : null,
    { type: 'separator' },
    { label: 'Neo v' + app.getVersion(), enabled: false },
    {
      label: 'Check for updates…',
      click: async () => {
        try {
          const v = await updater.checkOnce((l) => console.log('[echo]', l));
          if (v) {
            promptUpdate(v);
          } else {
            dialog.showMessageBox({
              type: 'info',
              message: 'Neo is up to date',
              detail: 'Version ' + app.getVersion() + ' is the latest.'
            });
          }
        } catch (e) {
          dialog.showErrorBox('Neo update check failed', String(e && e.message ? e.message : e));
        }
      }
    },
    terminalRunner && terminalRunner.permissions.terminal ? {
      // The device owner turned Terminal on in Neo; this is the local brake.
      label: 'Pause remote terminal',
      type: 'checkbox',
      checked: !!config.load().terminalPaused,
      click: (mi) => {
        config.save(Object.assign(config.load(), { terminalPaused: !!mi.checked }));
        if (mi.checked) terminalRunner.killAll('paused on this machine');
        refreshTray();
      }
    } : null,
    { type: 'separator' },
    {
      label: 'Quit',
      click: async () => {
        await shutdown();
        app.quit();
      }
    }
  ].filter(Boolean);
  return Menu.buildFromTemplate(template);
}

function refreshTray() {
  if (!tray) return;
  tray.setImage(trayImage(lastStatus.online, lastStatus.inUse));
  tray.setToolTip(
    lastStatus.inUse
      ? 'Neo is using your browser right now'
      : lastStatus.online
      ? 'Neo — browser bridge online (idle)'
      : 'Neo — browser bridge offline'
  );
  tray.setContextMenu(buildTrayMenu());
}

function createTray() {
  const icon = trayImage(false, false);
  // An empty image here is the failure that hid this menu for weeks, and it is
  // silent by nature: the Tray still exists, it just draws nothing. Say so.
  if (icon.isEmpty()) {
    console.log('[echo] TRAY ICON FAILED TO RENDER — the menu-bar item will be invisible');
  }
  tray = new Tray(icon);
  tray.setToolTip('Neo');
  refreshTray();
  tray.on('click', () => {
    if (process.platform === 'win32') createMainWindow();
  });
}

/** Quit and start this same app again. Remote recovery's last resort (the
 *  relaunch_app command, and a forced Update on a current version): it costs
 *  the person nothing they would notice, and it resets every piece of state a
 *  long-running app can wedge. */
async function relaunchApp(why) {
  console.log('[echo] Relaunching the app (' + (why || 'asked') + ')…');
  try {
    await shutdown();
  } catch (_e) { /* relaunch anyway */ }
  app.relaunch();
  app.exit(0);
}

async function toggleBridge() {
  try {
    if (bridge.running) {
      // Remember the CHOICE, not the outcome: the next launch restores what
      // the user asked for, so an update or a reboot doesn't silently leave
      // the bridge off on a laptop its owner is nowhere near.
      config.save({ bridgeWanted: false });
      await bridge.stop();
    } else {
      config.save({ bridgeWanted: true });
      await bridge.start();
    }
  } catch (e) {
    dialog.showErrorBox('Neo — browser bridge', String(e && e.message ? e.message : e));
  }
}

function wireBridge() {
  bridge = new Bridge();
  // The updater asks the bridge (over its pipe) whether a run has tabs open.
  updater.setBridgeProbe(() => bridge.pageTargets());
  // The heartbeat is this Mac's only two-way channel with Neo: it reports
  // the updater's state so the web app can say "0.5.1 available, held because
  // a run is using the bridge", and it installs when the reply says a person
  // tapped Update there.
  bridge._updateState = () => {
    const u = updater.getState();
    return {
      current: u.current,
      available: u.available,
      hold: u.hold,
      installing: u.installing,
      error: u.error,
      auto: config.load().autoUpdate !== false,
      last_check_at: u.lastCheckAt
    };
  };
  // {force: true} (0.8.8+): relaunch even when this IS the published
  // version, so a wedged app can be bounced from Neo without a new build.
  bridge._onUpdateCommand = (_want, opts) =>
    updater.updateNow((l) => console.log('[echo]', l), opts);
  // relaunch_app (0.8.8+): the same exit an update swap takes (shutdown()
  // stops Chrome and cloudflared first), then the same binary starts again.
  bridge._onRelaunchApp = () => relaunchApp('remote command');
  // A Mac whose display sleeps draws no browser frames, so the
  // pane hangs. Hold 'prevent-display-sleep' while Neo has a CDP session
  // attached; the last detach (or a 2 h per-session cap) releases it. The OS
  // drops the blocker on exit, so an update swap needs nothing from it.
  const keepAwake = new KeepAwake({
    blocker: powerSaveBlocker,
    wake: () => macWake(),
    log: (l) => console.log('[awake]', l)
  });
  bridge.on('cdp-session', (e) => {
    try {
      if (e && e.open) keepAwake.acquire(e.id);
      else if (e) keepAwake.release(e.id);
    } catch (_e) { /* never let this reach the bridge */ }
  });
  bridge.on('status', (s) => {
    lastStatus = s;
    refreshTray();
    if (settingsWindow && !settingsWindow.isDestroyed()) {
      settingsWindow.webContents.send('bridge-status', s);
    }
  });
  bridge.on('log', (line) => {
    // Console only; the secret is never part of these lines.
    console.log('[bridge]', line);
    if (settingsWindow && !settingsWindow.isDestroyed()) {
      settingsWindow.webContents.send('bridge-log', line);
    }
  });
}

function wireIMessage() {
  imessageRelay = new IMessageRelay();
  imessageStatus = imessageRelay.status();
  imessageRelay.on('status', (s) => {
    imessageStatus = s;
    refreshTray();
  });
  imessageRelay.on('log', (line) => console.log('[imessage]', line));
  // Hand the relay's status to the heartbeat. The relay has no network loop
  // of its own back to Neo (it only pushes messages), so the bridge's beat
  // is the one channel that can tell the server this half is alive — or why
  // it isn't.
  bridge._imessageState = () => imessageRelay.status();
  wireTerminal();
  wireSetup();
}

// ---- Remote terminal (terminal.js) ----
// Runs nothing until the device's OWNER turns Terminal on in Neo; the tray
// "Pause remote terminal" stops it locally regardless of the server.
function wireTerminal() {
  terminalRunner = new TerminalRunner();
  terminalRunner.on('log', (line) => {
    console.log('[terminal]', line);
    if (settingsWindow && !settingsWindow.isDestroyed()) {
      settingsWindow.webContents.send('bridge-log', '[terminal] ' + line);
    }
  });
  terminalRunner.on('status', () => refreshTray());
  bridge._terminalState = () => terminalRunner.status();
  terminalRunner.start();
}

// ---- Setup self-check (setup_check.js) ----
function wireSetup() {
  const env = setupCheck.macEnv({
    electron: { app, systemPreferences, shell, desktopCapturer },
    cfg: config.load(),
    relay: imessageRelay,
    oldCopies,
    appVersion: app.getVersion()
  });
  setup = new setupCheck.SetupCheck(env);
  // Every beat sends the current state; config is re-read so a tray toggle
  // of "Open at login" shows up on the next beat.
  bridge._setupState = () => {
    // Each beat also notices the person switching Neo off in System Settings
    // > Login Items, so an update later cannot switch it back on.
    syncLoginItem('beat');
    env.config = config.load();
    return setup.get();
  };
}

// Open at login is the PERSON's setting. Neo turns it on
// when it pairs, and puts it back after an update or the Echo->Neo rename
// (both can silently drop it) — but never when the person switched it off,
// whether in Neo (tray / Settings) or in System Settings > Login Items.
// The decision is setup_check.loginItemDecision; this only applies it.
function syncLoginItem(phase, opts, log) {
  const o = opts || {};
  try {
    const current = !!app.getLoginItemSettings().openAtLogin;
    const d = setupCheck.loginItemDecision(config.load(), current, {
      phase,
      renamed: !!o.renamed,
      version: app.getVersion()
    });
    if (d.set === true) {
      app.setLoginItemSettings({ openAtLogin: true });
      if (log) log('Open at login was off after an update — turned it back on.');
    }
    if (Object.keys(d.save).length) {
      config.save(d.save);
      if (d.save.openAtLoginDisabled === true && log) {
        log('Open at login was switched off in System Settings — leaving it off.');
      }
      if (d.save.openAtLoginDisabled !== undefined) refreshTray();
    }
  } catch (_e) {
    /* ignore: unsupported platform or sandbox */
  }
}

function setOpenAtLogin(on) {
  config.save({ openAtLoginDisabled: !on, openAtLoginSeenOn: !!on });
  try {
    app.setLoginItemSettings({ openAtLogin: !!on });
  } catch (_e) {
    /* ignore */
  }
  if (setup) setup.invalidate();
  refreshTray();
}

// A person asked for one grant (tray checklist or neo://setup). Ask macOS so
// Neo appears in the list, open the pane, then report the new state at once
// so the web app's checklist updates without waiting for the next beat.
async function grantItem(key) {
  if (!setupCheck.paneFor(key)) return;
  // The person's own click: their setting is now ON (same record as setOpenAtLogin).
  if (key === 'login_item') config.save({ openAtLoginDisabled: false, openAtLoginSeenOn: true });
  const env = setup ? setup.env : setupCheck.macEnv({
    electron: { app, systemPreferences, shell, desktopCapturer },
    cfg: config.load(), relay: imessageRelay, oldCopies, appVersion: app.getVersion()
  });
  try {
    await setupCheck.requestGrant(key, env);
  } catch (_e) { /* requestGrant never throws; belt and braces */ }
  if (setup) setup.invalidate();
  refreshTray();
  try {
    if (bridge && bridge._heartbeatOnce) bridge._heartbeatOnce(config.load());
  } catch (_e) { /* the next beat carries it */ }
}

function openPane(key) {
  grantItem(key);
}

function setupMenuItems() {
  if (!setup) return [];
  let s;
  try {
    s = setup.get();
  } catch (_e) {
    return [];
  }
  const list = setupCheck.checklist(s);
  if (!list.length && !s.old_copies) return [];
  const missing = setupCheck.missingCount(s);
  const sub = list.map((it) => {
    const mark = it.ok === true ? '✓' : it.ok === false ? '✗' : '?';
    if (it.key === 'login_item') {
      return {
        label: `${mark} ${it.title}`,
        type: 'checkbox',
        checked: !!it.ok,
        click: (mi) => setOpenAtLogin(mi.checked)
      };
    }
    return {
      label: `${mark} ${it.title}${it.ok === true ? '' : ' — open System Settings…'}`,
      toolTip: it.purpose,
      click: () => openPane(it.key)
    };
  });
  if (s.old_copies) {
    sub.push({ type: 'separator' });
    sub.push({
      label: '✗ Older Neo or Echo apps on this Mac — remove…',
      click: () => checkOldCopiesNow()
    });
  }
  sub.push({ type: 'separator' });
  sub.push({ label: 'Re-check now', click: () => { setup.invalidate(); setTimeout(refreshTray, 1500); refreshTray(); } });
  return [{
    label: missing ? `Setup checklist (${missing} to fix)` : 'Setup checklist ✓',
    submenu: sub
  }];
}

// ---- Which device is this window on? ----
// The web app's setup card offers Grant (a neo:// link, which opens Neo on
// the computer it is clicked on) only for the device it can PROVE it is on.
// Answer only a page from this app's own server, or the Settings window.
ipcMain.handle('device:this', (evt) => {
  let origin = '';
  try { origin = new URL(evt.senderFrame ? evt.senderFrame.url : evt.sender.getURL()).origin; } catch (_e) { origin = ''; }
  const fromSettings = settingsWindow && !settingsWindow.isDestroyed() &&
    evt.sender === settingsWindow.webContents;
  if (!fromSettings && !(origin && (origin === serverOrigin() || trustedOrigins.has(origin)))) return null;
  const { deviceLabel } = require('./bridge');
  return {
    device_id: (bridge && bridge.deviceId) || null,
    label: deviceLabel(),
    hostname: require('os').hostname(),
    platform: process.platform,
    version: require('./package.json').version
  };
});

// ---- IPC from the settings renderer ----
ipcMain.handle('config:get', fromWindow(() => settingsWindow, () => {
  const cfg = config.load();
  // Never send the raw secret to the renderer; just whether one is set.
  return {
    serverBase: server.base(cfg),
    hasSecret: !!cfg.secret,
    autoStartBridge: cfg.autoStartBridge,
    autoUpdate: cfg.autoUpdate !== false,
    openAtLogin: cfg.openAtLoginDisabled !== true,
    chromePath: cfg.chromePath,
    cloudflaredPath: cfg.cloudflaredPath
  };
}));

ipcMain.handle('config:save', fromWindow(() => settingsWindow, (_evt, patch) => {
  const clean = {};
  const origin = typeof patch.serverBase === 'string' ? server.normalize(patch.serverBase) : '';
  // Another server is another server however it was typed (deeplink.applyServer
  // drops the old one's token). First, so a password typed with it is kept.
  let changed = false;
  if (origin && origin === serverOrigin()) clean.serverBase = origin;
  else if (origin) changed = deeplink.applyServer(origin, config, server.normalize).changed;
  // Only overwrite the secret if the renderer sent a non-empty new value.
  if (typeof patch.secret === 'string' && patch.secret.length > 0) {
    clean.secret = patch.secret;
  }
  if (typeof patch.autoStartBridge === 'boolean') {
    clean.autoStartBridge = patch.autoStartBridge;
    // The setting and the menu-bar toggle are the same decision ("does this
    // device keep a bridge up?"), so they write the same field. Two
    // half-independent flags is how you get a Mac that is paired, ticked,
    // and dark.
    clean.bridgeWanted = patch.autoStartBridge;
  }
  if (typeof patch.autoUpdate === 'boolean') {
    clean.autoUpdate = patch.autoUpdate;
  }
  if (typeof patch.openAtLogin === 'boolean' &&
      patch.openAtLogin !== (config.load().openAtLoginDisabled !== true)) {
    setOpenAtLogin(patch.openAtLogin);
  }
  if (typeof patch.chromePath === 'string') clean.chromePath = patch.chromePath.trim();
  if (typeof patch.cloudflaredPath === 'string') {
    clean.cloudflaredPath = patch.cloudflaredPath.trim();
  }
  config.save(clean);
  // Pointing the app at a (new) server takes effect now: load it.
  if (changed) {
    connectedTo(origin, true);
  } else if (origin && mainWindow && !mainWindow.isDestroyed()) {
    let cur = '';
    try { cur = new URL(mainWindow.webContents.getURL()).origin; } catch (_e) { cur = ''; }
    if (cur !== origin) {
      trustedOrigins.add(origin);
      mainWindow.loadURL(origin + '/app/');
    }
  }
  // A setting that only takes effect at the NEXT launch is a setting that
  // looks broken: Avery ticked "start automatically" and reasonably expected
  // the bridge to come up. Ticking it starts the bridge now.
  // Unticking only means "don't start it next time" — it never yanks a
  // bridge out from under work that is already running.
  if (!changed && clean.autoStartBridge === true && bridge && !bridge.running) {
    bridge.start().catch((e) => console.log('[bridge] start failed:', e.message));
  }
  return { ok: true };
}));

ipcMain.handle('bridge:toggle', fromWindow(() => settingsWindow, async () => {
  await toggleBridge();
  return bridge.status();
}));

ipcMain.handle('bridge:status', fromWindow(() => settingsWindow, () => bridge.status()));

// ---- Updates (Settings panel + prompt) ----
ipcMain.handle('update:status', fromWindow(() => settingsWindow, () => updater.getState()));
ipcMain.handle('update:check', fromWindow(() => settingsWindow, async () => {
  try {
    await updater.checkOnce((l) => console.log('[echo]', l));
  } catch (e) {
    /* state.error carries it */
  }
  return updater.getState();
}));
ipcMain.handle('update:install', fromWindow(() => settingsWindow, async () => {
  try {
    await updater.installUpdate((l) => console.log('[echo]', l));
  } catch (e) {
    /* state.error carries it; app relaunches on success */
  }
  return updater.getState();
}));

// One dialog per discovered version: the user picks the moment; "Later"
// leaves it available in Settings → "Install update".
function promptUpdate(version) {
  const parent = mainWindow && !mainWindow.isDestroyed() ? mainWindow : undefined;
  // Auto-update is off (or an automatic install failed). When it is off and
  // the person has not dismissed the ask, the prompt also offers to turn it on.
  const offer = updater.autoUpdateAsk(config.load()) === 'offer';
  const opts = {
    type: 'info',
    buttons: ['Install & Relaunch', 'Later'],
    defaultId: 0,
    cancelId: 1,
    title: 'Neo update',
    message: `Neo ${version} is available`,
    detail:
      `You're on ${app.getVersion()}. Install now (takes a few seconds, ` +
      'the app relaunches itself) or later from Settings.'
  };
  if (offer) {
    opts.checkboxLabel = 'Always install updates automatically';
    opts.checkboxChecked = true;
  }
  dialog
    .showMessageBox(parent, opts)
    .then(({ response, checkboxChecked }) => {
      if (offer && checkboxChecked) config.save({ autoUpdate: true });
      if (response === 0) {
        updater.installUpdate((l) => console.log('[echo]', l)).catch((e) => {
          dialog.showErrorBox('Neo update failed', String(e && e.message ? e.message : e));
        });
      }
    })
    .catch(() => {});
}

// Once per launch: auto-update is OFF, so offer to turn it on, with
// "Don't show this again". Turning it on here is the same
// switch as Settings > "Install Neo updates automatically".
async function maybeOfferAutoUpdate() {
  if (updater.autoUpdateAsk(config.load()) !== 'offer') return;
  const parent = mainWindow && !mainWindow.isDestroyed() ? mainWindow : undefined;
  const { response, checkboxChecked } = await dialog.showMessageBox(parent, {
    type: 'question',
    buttons: ['Turn On', 'Not Now'],
    defaultId: 0,
    cancelId: 1,
    title: 'Neo updates',
    message: 'Turn on automatic updates?',
    detail:
      'Neo installs new versions by itself and relaunches when you are not ' +
      'using it. With this off, each update waits for you to say yes, so ' +
      'fixes can sit uninstalled. You can change this any time in Settings.',
    checkboxLabel: "Don't show this again",
    checkboxChecked: false
  });
  if (response === 0) {
    config.save({ autoUpdate: true });
  } else if (checkboxChecked) {
    config.save({ autoUpdateAskDismissed: true });
  }
}

async function shutdown() {
  try {
    if (imessageRelay) imessageRelay.stop();
  } catch (_e) {
    /* ignore */
  }
  try {
    if (bridge) await bridge.stop();
  } catch (_e) {
    /* ignore */
  }
}

app.whenReady().then(() => {
  // Echo -> Neo: a device paired as https://echo.<org> is moved to the
  // neo.<org> this build was stamped with (server.renamedTwin). Same server,
  // same device token — only the name the window shows and talks to changes.
  try {
    const moved = server.migrateRenamedHost();
    if (moved) console.log('[neo] server renamed: now ' + moved);
  } catch (e) {
    console.log('[neo] server rename check failed:', e && e.message);
  }
  wireBridge();
  wireIMessage();
  registerProtocol();
  wirePermissions();
  createMainWindow();
  createTray();
  // The setup checklist lives in the tray menu, which is otherwise rebuilt
  // only on bridge status changes; a grant made in System Settings should
  // show up without waiting for one.
  setInterval(refreshTray, 60 * 1000);
  if (pendingDeepLink) {
    const link = pendingDeepLink;
    pendingDeepLink = null;
    openDeepLink(link);
  }

  const log = (line) => console.log('[echo]', line);
  // An update swap leaves via app.exit(), which skips 'before-quit' — so the
  // updater has to be handed the shutdown itself. Without it the old build's
  // Chrome and cloudflared outlive the app that started them, and on Windows
  // they hold the install directory open against the swap's rename, which
  // rolls the update back every single time.
  updater.onBeforeSwapExit(shutdown);
  updater.start(log, promptUpdate);
  // Auto-update OFF: ask once per launch to turn it on (unless dismissed).
  setTimeout(() => {
    maybeOfferAutoUpdate().catch((e) => log('auto-update offer failed: ' + (e && e.message)));
  }, 20000);
  // Old Neo/Echo copies: a few seconds after launch, so it never competes
  // with the window coming up. macOS only; a no-op elsewhere.
  setTimeout(() => {
    maybeCheckOldCopies().catch((e) => log('old-copies check failed: ' + (e && e.message)));
  }, 6000);

  // No focus wrangling needed: the bridge Chrome starts WINDOWLESS
  // (--no-startup-window), so launching Neo shows exactly one window — Neo.
  const startBridge = () =>
    bridge.start().catch((e) => console.log('[bridge] auto-start failed:', e.message));
  // The iMessage relay rides the same paired-device token; darwin-only (it
  // no-ops elsewhere). It needs no Chrome/tunnel, so it starts whenever the
  // device is paired.
  const startIMessage = () => imessageRelay.start();

  const cfg = config.load();
  // This launch is the Neo.app that just replaced an Echo.app (updater.js).
  // A paired Mac registered Echo.app as a login item when it paired; point
  // that at Neo.app now, or the Mac comes back after a reboot with no app.
  const renamedFrom = updater.takeRenameNote();
  if (renamedFrom) {
    log(`Now running as Neo.app (replaced ${renamedFrom}.app).`);
  }
  // The rename moves the login item to Neo.app — unless the person had
  // switched it off, which syncLoginItem honours like every other launch.
  syncLoginItem('launch', { renamed: !!renamedFrom }, log);
  if (cfg.secret) {
    // Presence heartbeat runs for the app's lifetime once paired — even if
    // the bridge is off or broken, the server sees this device (and WHY the
    // bridge is down), instead of the old total silence.
    bridge.startPresence();
    startIMessage();
  }
  if (config.shouldStartBridge(cfg)) {
    startBridge();
  } else if (!cfg.secret) {
    // Zero-config: mint a device token off the signed-in Neo session, then
    // bring the bridge up and keep it up across reboots.
    stopPairing = pairing.ensurePaired(() => {
      stopPairing = null;
      // Just paired: open at login by default, unless the person already
      // said no (the setting survives an unpair/re-pair).
      syncLoginItem('launch', {}, log);
      bridge.startPresence();
      startBridge();
      startIMessage();
    }, log);
  }

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createMainWindow();
  });
});

// Keep the app alive in the tray when all windows are closed (the bridge is
// the point of the app; it shouldn't die just because the Neo window closed).
app.on('window-all-closed', () => {
  // Intentionally do NOT quit; the tray keeps the bridge running.
});

app.on('before-quit', async (event) => {
  if (bridge && bridge.running) {
    event.preventDefault();
    await shutdown();
    app.exit(0);
  }
});
