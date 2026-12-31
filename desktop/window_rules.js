'use strict';
// Which pages stay in Neo's window and which go to the system browser.
//
// A link from a Neo page to somewhere else opens in the system browser. A
// SIGN-IN must not: only Neo's window holds the session that started it, so an
// answer that lands in another browser is refused there. Neo's own server
// starts a sign-in by redirecting the window to the service, so a window that
// is on somebody else's page is in the middle of one. It stays until the
// service sends it back, whichever service it is, but for SIGN_IN_MS at most:
// the window has no address bar, so it must not become a browser. After that
// the next link opens in the system browser and the window goes back to Neo.
//
// AUTH_HOSTS are the pages a Neo page may open directly: the login form posts
// to them, and a post replayed in another browser becomes a GET (AADSTS900561).
const AUTH_HOSTS = new Set([
  'login.microsoftonline.com',
  'login.live.com',
  'login.microsoft.com',
  'device.login.microsoftonline.com',
  'accounts.google.com'
]);

const SIGN_IN_MS = 15 * 60 * 1000;

function parse(url) {
  try { return new URL(String(url)); } catch (_e) { return null; }
}

function isInternal(url, trusted) {
  const u = parse(url);
  return !!u && (trusted.has(u.origin) || AUTH_HOSTS.has(u.hostname));
}

// The window shows a page that is not Neo's: a sign-in is under way. `away` is
// how long ago it left Neo, in milliseconds.
function inSignIn(current, trusted, away) {
  const c = parse(current);
  return !!c && c.protocol === 'https:' && !trusted.has(c.origin) && away < SIGN_IN_MS;
}

function staysInside(url, current, trusted, away) {
  if (isInternal(url, trusted)) return true;
  const u = parse(url);
  return !!u && u.protocol === 'https:' && inSignIn(current, trusted, away);
}

function opensInside(url, current, trusted, away) {
  if (staysInside(url, current, trusted, away)) return true;
  // Neo's connect screens open an empty window in the tap and send it to the
  // sign-in a moment later; refusing it pushed the sign-in into this window.
  const c = parse(current);
  return url === 'about:blank' && !!c && trusted.has(c.origin);
}

// When the window left Neo (null while it shows Neo), after it went to `url`.
function leftNeo(url, trusted, before, now) {
  const u = parse(url);
  if (!u || u.protocol !== 'https:' || trusted.has(u.origin)) return null;
  return before === null ? now : before;
}

// The server moved: one of Neo's own /app pages answered with a redirect to the
// /app of another https origin. Returns that origin, or ''. Only the first hop
// of a page the window ASKED Neo for counts. A sign-in is also a redirect from
// Neo, to an address somebody typed into an app's record.
function movedServer(asked, url, trusted) {
  const a = parse(asked);
  const u = parse(url);
  const isApp = (p) => p === '/app' || p.startsWith('/app/');
  if (!a || !u || !trusted.has(a.origin) || !isApp(a.pathname)) return '';
  if (u.protocol !== 'https:' || trusted.has(u.origin) || !isApp(u.pathname)) return '';
  return u.username || u.password ? '' : u.origin;
}

// May a page use this browser feature? 'yes', 'no' or 'ask' (the person).
// `top` is the page the window shows: what Neo's page frames, it has allowed.
const HARMLESS = new Set(['fullscreen', 'clipboard-sanitized-write', 'storage-access',
  'top-level-storage-access']);
function mayUse(permission, page, top, trusted) {
  const own = (url) => {
    const u = parse(url);
    return !!u && (u.protocol === 'file:' || trusted.has(u.origin));
  };
  if (HARMLESS.has(permission) || own(page)) return 'yes';
  // Opening another app: a sign-in page may hand over to an authenticator, and
  // no page needs its frame's leave for it, so the person says.
  if (permission === 'openExternal') return 'ask';
  return own(top) ? 'yes' : 'no';
}

// Put the rules on a window and on every window it opens. `opts`: trusted,
// openExternal(url), over(win, child): a sign-in took too long, opened (a Set):
// the windows opened from this one. `since`: when the window that opened this
// one left Neo; its sign-in's time runs on until this one shows Neo itself.
function guard(win, opts, child, since = null) {
  const { trusted, openExternal, over, opened: open } = opts;
  const contents = win.webContents;
  const current = () => contents.getURL();
  let leftAt = null;
  // An empty window Neo's page opened, waiting to be sent to a sign-in.
  let empty = !!child && !/^https?:/.test(current());
  const away = () => (leftAt === null ? 0 : Date.now() - leftAt);
  if (child) leftAt = leftNeo(current(), trusted, since, Date.now());
  if (child && open) {
    open.add(win);
    win.on('closed', () => open.delete(win));
  }
  contents.on('did-navigate', (_e, url) => {
    if (/^https?:/.test(url)) empty = false;
    const u = parse(url);
    if (u && trusted.has(u.origin)) since = null; // that sign-in is done
    leftAt = leftNeo(url, trusted, leftAt === null ? since : leftAt, Date.now());
  });
  contents.setWindowOpenHandler(({ url }) => {
    if (opensInside(url, current(), trusted, away())) return { action: 'allow' };
    openExternal(url);
    return { action: 'deny' };
  });
  contents.on('did-create-window', (opened) => guard(opened, opts, true, leftAt));
  contents.on('will-navigate', (event, url) => {
    if (staysInside(url, current(), trusted, away())) return;
    if (empty && /^https:/.test(url)) return;
    event.preventDefault();
    openExternal(url);
    if (leftAt !== null) over(win, !!child);
  });
}

module.exports = {
  AUTH_HOSTS, SIGN_IN_MS, isInternal, staysInside, opensInside, leftNeo, movedServer, mayUse, guard
};
