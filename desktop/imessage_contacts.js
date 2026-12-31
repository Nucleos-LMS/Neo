'use strict';
// iMessage contact names.
//
// Neo's iMessage store keys every message by its raw chat.db handle
// ("+14155550123", "alex@example.com") and had no NAMES. This module reads the
// Mac's Contacts database read-only, maps each handle that actually appears in
// chat.db to a display name, and uploads ONLY those pairs to
// POST /api/desktop/imessage/contacts. The rest of the address book never
// leaves the Mac.
//
//   * Contacts live in ~/Library/Application Support/AddressBook/
//     AddressBook-v22.abcddb plus Sources/*/AddressBook-v22.abcddb (one per
//     account). All of them are read; a missing/empty one is skipped.
//   * Read with /usr/bin/sqlite3 -readonly -json, same as chat.db. Needs the
//     Full Disk Access the relay already has.
//   * Rebuilt at most every 6 h, or sooner (min 5 min apart) when a Contacts
//     db's mtime or chat.db's handle count changes. Uploaded when the map
//     differs from the last successful upload, or once a day regardless.
//   * Never fatal and never blocks the relay: errors are logged once and
//     retried on the next due window.

const { execFile } = require('child_process');
const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');

const AB_ROOT = path.join(os.homedir(), 'Library', 'Application Support', 'AddressBook');
const AB_FILE = 'AddressBook-v22.abcddb';
const REBUILD_MS = 6 * 60 * 60 * 1000;
const MIN_REBUILD_MS = 5 * 60 * 1000;
const CHECK_MS = 60 * 1000;
const REPOST_MS = 24 * 60 * 60 * 1000;
const MAX_UPLOAD = 5000;

/** Phone → E.164-ish key. A 10-digit number is assumed US (+1). Extensions
 *  ("x123", ";ext=", ",") are dropped. Returns '' when there are no digits. */
function normPhone(raw) {
  let s = String(raw || '').trim();
  if (!s) return '';
  s = s.replace(/\s*(?:ext\.?|x|;|,|#).*$/i, '');
  const plus = s.startsWith('+');
  let digits = s.replace(/\D/g, '');
  if (!digits) return '';
  if (plus) return '+' + digits;
  if (digits.startsWith('00') && digits.length > 9) return '+' + digits.slice(2);
  if (digits.length === 10) return '+1' + digits;
  if (digits.length === 11 && digits[0] === '1') return '+' + digits;
  // Short codes and odd local numbers: digits only, so both sides of the
  // join (address book and chat.db) land on the same key.
  return digits;
}

/** The join key for a chat.db handle or an address-book value. */
function handleKey(raw) {
  const s = String(raw || '').trim();
  if (!s) return '';
  if (s.includes('@')) return s.toLowerCase();
  return normPhone(s);
}

function displayName(r) {
  const clean = (v) => String(v || '').replace(/\s+/g, ' ').trim();
  const full = [clean(r.first), clean(r.last)].filter(Boolean).join(' ');
  return full || clean(r.nick) || clean(r.org);
}

/** abRows: [{first,last,nick,org,value}] from every Contacts db.
 *  chatHandles: raw handle ids from chat.db.
 *  → [{handle, name}] keyed by the RAW chat.db handle, sorted, only for
 *  handles that resolve. */
function buildNameMap(abRows, chatHandles) {
  const byKey = new Map();
  for (const r of abRows || []) {
    const key = handleKey(r.value);
    const name = displayName(r);
    if (!key || !name || byKey.has(key)) continue;
    byKey.set(key, name);
  }
  const out = new Map();
  for (const h of chatHandles || []) {
    const raw = String(h || '').trim();
    if (!raw || out.has(raw)) continue;
    const name = byKey.get(handleKey(raw));
    if (name) out.set(raw, name);
  }
  return [...out.entries()]
    .sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0))
    .map(([handle, name]) => ({ handle, name }));
}

const AB_SQL =
  `SELECT r.ZFIRSTNAME AS first, r.ZLASTNAME AS last, r.ZNICKNAME AS nick,
          r.ZORGANIZATION AS org, p.ZFULLNUMBER AS value
     FROM ZABCDPHONENUMBER p JOIN ZABCDRECORD r ON r.Z_PK = p.ZOWNER
   UNION ALL
   SELECT r.ZFIRSTNAME, r.ZLASTNAME, r.ZNICKNAME, r.ZORGANIZATION, e.ZADDRESS
     FROM ZABCDEMAILADDRESS e JOIN ZABCDRECORD r ON r.Z_PK = e.ZOWNER`;

function sqliteAt(dbPath, sql) {
  return new Promise((resolve, reject) => {
    execFile(
      '/usr/bin/sqlite3',
      ['-readonly', '-json', dbPath, sql],
      { maxBuffer: 64 * 1024 * 1024, timeout: 20000 },
      (err, stdout, stderr) => {
        if (err) return reject(new Error(String(stderr || err.message).trim()));
        const out = String(stdout || '').trim();
        if (!out) return resolve([]);
        try {
          resolve(JSON.parse(out));
        } catch (e) {
          reject(new Error('sqlite3 JSON parse failed: ' + e.message));
        }
      }
    );
  });
}

function listContactDbs(root = AB_ROOT, fsMod = fs) {
  const out = [];
  const top = path.join(root, AB_FILE);
  if (fsMod.existsSync(top)) out.push(top);
  let sources = [];
  try {
    sources = fsMod.readdirSync(path.join(root, 'Sources'));
  } catch (_e) {
    /* no Sources dir */
  }
  for (const s of sources) {
    const p = path.join(root, 'Sources', s, AB_FILE);
    if (fsMod.existsSync(p)) out.push(p);
  }
  return out;
}

class ContactsSync {
  /** deps: chatSqlite(sql) (the relay's chat.db reader), abSqlite(db, sql),
   *  listDbs(), mtime(path), post(cfg, contacts) → Promise, now(), log(line). */
  constructor(deps = {}) {
    this.abSqlite = deps.abSqlite || sqliteAt;
    this.listDbs = deps.listDbs || (() => listContactDbs());
    this.mtime = deps.mtime || ((p) => {
      try { return fs.statSync(p).mtimeMs; } catch (_e) { return 0; }
    });
    this.post = deps.post || defaultPost;
    this.now = deps.now || (() => Date.now());
    this.log = deps.log || (() => {});
    this.chatSqlite = deps.chatSqlite || null;
    this.lastCheck = 0;
    this.lastBuild = 0;
    this.lastSig = null;
    this.lastPostHash = null;
    this.lastPostAt = 0;
    this.lastError = null;
    this.inFlight = null;
  }

  async _signature() {
    const dbs = this.listDbs();
    const parts = dbs.map((p) => p + ':' + this.mtime(p));
    const n = await this.chatSqlite('SELECT COUNT(*) AS n FROM handle');
    parts.push('handles:' + Number((n[0] || {}).n || 0));
    return { dbs, sig: parts.join('|') };
  }

  /** One due-check. Returns the number of contacts uploaded (0 = nothing
   *  sent this time). Never throws. */
  async syncIfDue(cfg) {
    if (this.inFlight) return this.inFlight;
    this.inFlight = this._run(cfg).finally(() => { this.inFlight = null; });
    return this.inFlight;
  }

  async _run(cfg) {
    const now = this.now();
    if (now - this.lastCheck < CHECK_MS) return 0;
    this.lastCheck = now;
    try {
      const { dbs, sig } = await this._signature();
      const age = now - this.lastBuild;
      const changed = sig !== this.lastSig;
      if (this.lastBuild && !(age >= REBUILD_MS || (changed && age >= MIN_REBUILD_MS))) {
        return 0;
      }
      const abRows = [];
      for (const db of dbs) {
        try {
          abRows.push(...(await this.abSqlite(db, AB_SQL)));
        } catch (_e) {
          /* a Source without the tables (or locked) is skipped */
        }
      }
      const handles = (await this.chatSqlite('SELECT DISTINCT id FROM handle'))
        .map((r) => r.id);
      const contacts = buildNameMap(abRows, handles).slice(0, MAX_UPLOAD);
      this.lastBuild = now;
      this.lastSig = sig;
      const hash = crypto.createHash('sha256').update(JSON.stringify(contacts)).digest('hex');
      if (hash === this.lastPostHash && now - this.lastPostAt < REPOST_MS) return 0;
      if (!dbs.length) return 0; // no Contacts on this Mac: nothing to say
      await this.post(cfg, contacts);
      this.lastPostHash = hash;
      this.lastPostAt = now;
      this.lastError = null;
      this.log(`contacts: ${contacts.length} handle name(s) synced.`);
      return contacts.length;
    } catch (e) {
      const msg = String((e && e.message) || e);
      if (msg !== this.lastError) {
        this.lastError = msg;
        this.log('contacts: ' + msg);
      }
      // Retry on the next check window rather than waiting 6 h.
      this.lastBuild = 0;
      return 0;
    }
  }
}

async function defaultPost(cfg, contacts) {
  const res = await fetch(
    require('./server').base(cfg) + '/api/desktop/imessage/contacts',
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ secret: cfg.secret, full: true, contacts }),
      signal: AbortSignal.timeout(30000)
    }
  );
  if (res.status !== 200) throw new Error('contacts upload HTTP ' + res.status);
}

let _shared = null;
/** The relay's hook: fire-and-forget, one shared syncer per process. */
function syncIfDue(cfg, chatSqlite, log) {
  if (!_shared) _shared = new ContactsSync({ chatSqlite, log });
  return _shared.syncIfDue(cfg).catch(() => 0);
}

module.exports = {
  normPhone,
  handleKey,
  displayName,
  buildNameMap,
  listContactDbs,
  ContactsSync,
  syncIfDue
};
