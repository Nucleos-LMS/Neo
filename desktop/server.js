'use strict';
// Which Neo server this desktop app belongs to.
//
// There is NO hostname in this code. The answer comes from, in order:
//   1. ~/.neo-desktop/config.json (or legacy ~/.echo-desktop) `serverBase` — written by the installer
//      (install.sh / install.ps1 are handed the server's own origin), by a
//      successful pairing, or by the user in Settings;
//   2. server-default.json next to this file — stamped at publish time by
//      tools/publish_desktop.sh from the PUBLISHING instance's public_base_url
//      (so a build downloaded from a server already knows that server, and an
//      existing install that self-updates keeps talking to the same host);
//   3. nothing — the app asks (main.js shows a "connect to your server" page
//      and opens Settings) instead of silently phoning another org's server.
//
// A server may move hosts (echo.<org> -> neo.<org>): the old host keeps
// answering the API and 301s only page loads. main.js follows such a
// redirect for the window and records the new origin with adopt().
const fs = require('fs');
const path = require('path');

const config = require('./config');

const STAMP_PATH = path.join(__dirname, 'server-default.json');

function normalize(raw) {
  const s = String(raw || '').trim().replace(/\/+$/, '');
  if (!s) return '';
  let u;
  try {
    u = new URL(s);
  } catch (_e) {
    return '';
  }
  if (u.protocol !== 'https:' && u.protocol !== 'http:') return '';
  // Plain http only for a loopback/dev server; anything real is https.
  if (u.protocol === 'http:' && !/^(localhost|127\.0\.0\.1|\[::1\])$/.test(u.hostname)) {
    return '';
  }
  return u.origin;
}

function stampedDefault() {
  try {
    const j = JSON.parse(fs.readFileSync(STAMP_PATH, 'utf8'));
    return normalize(j && j.serverBase);
  } catch (_e) {
    return '';
  }
}

// The product was renamed Echo -> Neo, and a server that served members at
// echo.<org> serves the SAME instance at neo.<org> (one backend, one device
// store: a paired device's token is not tied to a host). Installs paired
// before the rename saved serverBase = https://echo.<org>, so the window,
// its title and every link kept saying "echo". When the
// build this install runs was stamped with that host's neo.<org> twin, the
// saved host is the old name of the stamped one: use the stamped one.
// ONLY that exact pair moves — any other saved server (a different org, a
// custom host, a dev box) is the person's choice and is left alone, and the
// code still names no hostname (the stamp does).
function renamedTwin(saved, stamp) {
  const a = normalize(saved);
  const b = normalize(stamp);
  if (!a || !b || a === b) return '';
  let ua;
  let ub;
  try {
    ua = new URL(a);
    ub = new URL(b);
  } catch (_e) {
    return '';
  }
  if (ua.protocol !== ub.protocol || ua.port !== ub.port) return '';
  const h = ua.hostname.toLowerCase();
  if (!h.startsWith('echo.') || h.length <= 5) return '';
  return ub.hostname.toLowerCase() === 'neo.' + h.slice(5) ? b : '';
}

// The server origin ("" when this install was never told one).
// `stamp` overrides the bundled server-default.json (tests).
function base(cfg, stamp) {
  const c = cfg || config.load();
  const st = stamp === undefined ? stampedDefault() : normalize(stamp);
  const saved = normalize(c.serverBase);
  return renamedTwin(saved, st) || saved || st;
}

// Persist the Echo -> Neo host move (renamedTwin) into the config, once, at
// launch. Returns the new origin when it moved, else "". The device token is
// kept: the same server answers on both hosts.
function migrateRenamedHost(stamp) {
  const st = stamp === undefined ? stampedDefault() : normalize(stamp);
  const moved = renamedTwin(config.load().serverBase, st);
  if (moved) config.save({ serverBase: moved });
  return moved;
}

function appUrl(cfg) {
  const b = base(cfg);
  return b ? b + '/app/' : '';
}

// Remember a server origin (pairing succeeded against it, or the server
// 301-moved its pages there). Returns the stored origin or "".
function adopt(origin) {
  const o = normalize(origin);
  if (!o) return '';
  const cur = normalize(config.load().serverBase);
  if (cur !== o) config.save({ serverBase: o });
  return o;
}

// The window title: which instance this window is, at a glance (
// a device pointed at the wrong server looked exactly like the right one).
function windowTitle(origin) {
  let host = '';
  try { host = origin ? new URL(origin).host : ''; } catch (_e) { host = ''; }
  return host ? `Neo \u2014 ${host}` : 'Neo';
}

module.exports = {
  base, appUrl, adopt, normalize, stampedDefault, windowTitle, renamedTwin,
  migrateRenamedHost, STAMP_PATH
};
