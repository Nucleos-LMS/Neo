'use strict';
// Zero-config pairing.
//
// The main window is the signed-in Neo PWA, so the app's default session
// already holds Avery's authenticated cookie. We use it (via net.fetch, which
// rides Chromium's cookie jar — HttpOnly included) to call
// POST /api/desktop/pair, which mints a per-device bridge token. That token
// is saved to the chmod-600 config and used by the bridge heartbeat from then
// on. No hand-copied ECHO_DESKTOP_SECRET, no terminal.
//
// pairing succeeds exactly once; re-pairing the same hostname replaces the
// old token server-side, so a wiped config heals itself on next launch.

const { net } = require('electron');
const os = require('os');

const config = require('./config');
const server = require('./server');

async function tryPair() {
  const cfg = config.load();
  if (cfg.secret) return { ok: true, already: true };
  const base = server.base(cfg);
  if (!base) return { ok: false, reason: 'no-server' };
  let res;
  try {
    res = await net.fetch(base + '/api/desktop/pair', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ label: require('./bridge').deviceLabel() }),
      credentials: 'include'
    });
  } catch (e) {
    return { ok: false, reason: 'network: ' + (e && e.message ? e.message : e) };
  }
  if (res.status === 401) return { ok: false, reason: 'not-signed-in' };
  if (!res.ok) return { ok: false, reason: 'http ' + res.status };
  const data = await res.json().catch(() => null);
  if (!data || !data.ok || !data.token) return { ok: false, reason: 'bad-response' };
  // Pin the device to the server it paired with (the stamp may change later).
  config.save({ secret: data.token, autoStartBridge: true, serverBase: base });
  return { ok: true };
}

// Keep trying until the user signs in (the app may launch signed-out).
// onPaired fires once, after the token is saved.
function ensurePaired(onPaired, log) {
  const cfg = config.load();
  if (cfg.secret) {
    onPaired({ already: true });
    return () => {};
  }
  let stopped = false;
  const attempt = async () => {
    if (stopped) return;
    const r = await tryPair();
    if (r.ok) {
      stopped = true;
      clearInterval(timer);
      if (log) log('Paired with Neo server — bridge token saved.');
      onPaired(r);
    } else if (log && r.reason !== 'not-signed-in') {
      log('Pairing attempt failed: ' + r.reason);
    }
  };
  const timer = setInterval(attempt, 20000);
  attempt();
  return () => {
    stopped = true;
    clearInterval(timer);
  };
}

module.exports = { tryPair, ensurePaired };
