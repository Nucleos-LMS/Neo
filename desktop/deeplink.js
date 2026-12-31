'use strict';
// neo://connect?server=<origin> — "Connect this Mac" / "Connect this PC" from the web app.
//
// The web app's Settings -> Desktop app pane links to
// neo://connect?server=<its own origin>. macOS hands the URL to Neo.app (the
// scheme is registered in Info.plist by publish_desktop.sh --protocol, and at
// runtime by app.setAsDefaultProtocolClient). Opening it points this install
// at THAT server: no terminal, no typing a hostname, and a stale value (an
// install still pointed at an old host) is replaced.
//
// A link is a request, never an instruction. Any web page can try to open a
// neo:// URL, so:
//   * only https servers are accepted (no http, not even loopback: a dev
//     server is set in Settings by hand), with no user:password@ part;
//   * nothing is written until the person confirms "Connect Neo to <host>?";
//   * moving to a DIFFERENT server drops the old device token, so this
//     computer re-pairs with the new server instead of sending the old
//     server's token anywhere.
//
// Pure module (no electron import): main.js passes in the confirm dialog and
// the config store, and the tests drive it with fakes.

const PROTOCOL = 'neo';

function parseConnectUrl(raw) {
  let u;
  try {
    u = new URL(String(raw || '').trim());
  } catch (_e) {
    return { ok: false, reason: 'not a link' };
  }
  if (u.protocol !== PROTOCOL + ':') return { ok: false, reason: 'not a neo:// link' };
  // neo://connect?... puts "connect" in the host; neo:connect?... in the path.
  const action = (u.hostname || u.pathname || '').replace(/^\/+|\/+$/g, '').toLowerCase();
  if (action !== 'connect') return { ok: false, reason: 'unknown neo:// action' };
  const target = u.searchParams.get('server');
  if (!target) return { ok: false, reason: 'no server in the link' };
  let s;
  try {
    s = new URL(target);
  } catch (_e) {
    return { ok: false, reason: 'the server is not a valid address' };
  }
  if (s.protocol !== 'https:') return { ok: false, reason: 'the server must use https' };
  if (s.username || s.password) return { ok: false, reason: 'the server address carries a login' };
  if (!s.hostname) return { ok: false, reason: 'the server has no host' };
  return { ok: true, origin: s.origin, host: s.host };
}

// The first neo:// argument on a command line (Windows/Linux hand the URL to
// the app as an argv entry; macOS uses the open-url event instead).
function findDeepLink(argv) {
  for (const a of argv || []) {
    if (typeof a === 'string' && a.toLowerCase().startsWith(PROTOCOL + ':')) return a;
  }
  return null;
}

// Handle one link: parse, ask, then write. opts:
//   confirm({host, origin, currentHost}) -> Promise<boolean> | boolean
//   config  — { load(), save(partial) } (desktop/config.js)
//   normalize(origin) -> origin|'' (desktop/server.js normalize)
// Returns {ok, origin, host, changed} or {ok:false, reason}.
async function handleConnectUrl(raw, opts) {
  const parsed = parseConnectUrl(raw);
  if (!parsed.ok) return parsed;
  const { config, confirm } = opts;
  const normalize = opts.normalize || ((o) => o || '');
  const cur = normalize(config.load().serverBase);
  let currentHost = '';
  try { currentHost = cur ? new URL(cur).host : ''; } catch (_e) { currentHost = ''; }
  const yes = await confirm({ host: parsed.host, origin: parsed.origin, currentHost });
  if (yes !== true) return { ok: false, reason: 'declined' };
  const { changed } = applyServer(parsed.origin, config, normalize);
  return { ok: true, origin: parsed.origin, host: parsed.host, changed };
}

// Point the install at ``origin`` (already validated). A token belongs to the
// server that minted it, so a DIFFERENT server drops it and the app re-pairs.
// The Echo -> Neo rename (echo.<org> -> neo.<org>, server.renamedTwin) is the
// SAME server under its new name: the token stays, so "Connect this Mac" from
// neo.<org> on a device still saved as echo.<org> does not unpair it.
function applyServer(origin, config, normalize) {
  const norm = normalize || ((o) => o || '');
  const cur = norm(config.load().serverBase);
  const changed = cur !== origin;
  const renamed = changed && !!cur && require('./server').renamedTwin(cur, origin) === origin;
  const patch = { serverBase: origin };
  if (changed && !renamed) patch.secret = '';
  config.save(patch);
  return { changed };
}

// The "Which Neo?" window's typed address. Same rules as Settings
// (server.normalize: https, or http on loopback for a dev server).
function connectTyped(address, opts) {
  const origin = opts.normalize(address);
  if (!origin) {
    return { ok: false, error: 'Enter your Neo address, starting with https://' };
  }
  const { changed } = applyServer(origin, opts.config, opts.normalize);
  return { ok: true, origin, changed };
}

// Every action a neo:// link may ask for (0.8.4). `connect` points the app at
// a server (confirmed first); `open` just brings Neo forward (macOS launches
// the app for the link if it isn't running, which is the point: the web
// app's "Open Neo" button); `setup?item=<grant>` asks macOS for one grant.
// A setup link can only ever raise macOS's OWN permission prompt or open a
// fixed System Settings pane, so any page may send one: the person still
// decides in System Settings.
const SETUP_ITEMS = ['accessibility', 'screen', 'full_disk', 'automation_messages', 'login_item'];

function parseAction(raw) {
  let u;
  try {
    u = new URL(String(raw || '').trim());
  } catch (_e) {
    return { ok: false, reason: 'not a link' };
  }
  if (u.protocol !== PROTOCOL + ':') return { ok: false, reason: 'not a neo:// link' };
  const action = (u.hostname || u.pathname || '').replace(/^\/+|\/+$/g, '').toLowerCase();
  if (action === 'connect') return { ok: true, action: 'connect' };
  if (action === 'open') return { ok: true, action: 'open' };
  if (action === 'setup') {
    const item = String(u.searchParams.get('item') || '').toLowerCase();
    if (!SETUP_ITEMS.includes(item)) return { ok: false, reason: 'unknown setup item' };
    return { ok: true, action: 'setup', item };
  }
  return { ok: false, reason: 'unknown neo:// action' };
}

module.exports = {
  PROTOCOL, SETUP_ITEMS, parseAction, parseConnectUrl, findDeepLink, handleConnectUrl, applyServer, connectTyped
};
