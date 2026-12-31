'use strict';
// Neo Desktop — iMESSAGE RELAY (macOS only)
//
// Watches Messages.app's chat.db for new rows and relays them to Neo's
// server (POST /api/desktop/imessage/inbound); drains the server's outbox
// (POST /api/desktop/imessage/outbox) and delivers each pending message
// through Messages.app via osascript. Auth is the same paired-device token
// the browser bridge uses.
//
// Policy (server-enforced, mirrored here): inbound texts are RECORDED ONLY.
// The one exception is the owner's SELF-CHAT (texting their own handle = texting
// Neo) — the server treats those as task turns. Outbound to anyone else only
// ever appears in the outbox after the owner approves a draft card.
//
// Implementation notes:
//   * Reads chat.db with the system /usr/bin/sqlite3 CLI (-readonly -json) —
//     no native Node module, so the Linux-side packaging pipeline is
//     unaffected. Requires Full Disk Access for Echo.app (TCC), else sqlite3
//     fails with "unable to open database file" → surfaced as a status hint.
//   * message.text is often NULL on modern macOS; the real body lives in the
//     attributedBody typedstream blob. We hex() it in SQL and extract the
//     NSString payload with the standard heuristic.
//   * Sends use `osascript -e '<on run argv…>' -- body target` so the body is
//     passed as an argv (no AppleScript string-quoting injection). Requires
//     the Automation (Apple Events → Messages) permission on first send.
//   * First run anchors a few hundred rows back (not at zero) so Neo gets
//     recent context without replaying years of history; the server is
//     idempotent by guid anyway.

const { EventEmitter } = require('events');
const { execFile } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');

const config = require('./config');

const CHAT_DB = path.join(os.homedir(), 'Library', 'Messages', 'chat.db');
const STATE_PATH = path.join(config.CONFIG_DIR, 'imessage-state.json');
const APPLE_EPOCH_OFFSET_S = 978307200; // 2001-01-01 → unix epoch
const POLL_MS = 5000;
const BACKFILL_ROWS = 300; // first-run context, not full history
const BATCH_ROWS = 100; // per poll; chunks of <=100 keep hex blobs sane
const SENT_GUARD_MS = 15 * 60 * 1000;
// Liveness probes. The relay can report "running, no
// error" while Messages.app is signed in to another Apple
// account and chat.db gets no new rows: a relay that polls an empty table
// successfully looks exactly like a healthy one. These two cheap reads make
// that state visible in the beat. Neither may ever throw into the tick.
const NEWEST_EVERY_MS = 5 * 60 * 1000;
const SIGNIN_EVERY_MS = 10 * 60 * 1000;

function loadState() {
  try {
    return JSON.parse(fs.readFileSync(STATE_PATH, 'utf8'));
  } catch (_e) {
    return {};
  }
}

function saveState(state) {
  try {
    fs.mkdirSync(config.CONFIG_DIR, { recursive: true, mode: 0o700 });
    fs.writeFileSync(STATE_PATH, JSON.stringify(state), { mode: 0o600 });
  } catch (_e) {
    /* best effort */
  }
}

function sqlite(sql) {
  return new Promise((resolve, reject) => {
    execFile(
      '/usr/bin/sqlite3',
      ['-readonly', '-json', CHAT_DB, sql],
      { maxBuffer: 32 * 1024 * 1024, timeout: 15000 },
      (err, stdout, stderr) => {
        if (err) {
          return reject(new Error(String(stderr || err.message).trim()));
        }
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

/** Extract the visible string from an attributedBody typedstream blob (hex).
 *  Standard heuristic: the bytes after the "NSString" class marker carry a
 *  '+' (0x2b) then a length (1/2/4 bytes) then the UTF-8 payload. */
function textFromAttributedBody(hexStr) {
  if (!hexStr) return '';
  let buf;
  try {
    buf = Buffer.from(hexStr, 'hex');
  } catch (_e) {
    return '';
  }
  const marker = buf.indexOf(Buffer.from('NSString'));
  if (marker === -1) return '';
  const plus = buf.indexOf(0x2b, marker + 8);
  if (plus === -1 || plus - marker > 24) return '';
  let i = plus + 1;
  let len = buf[i];
  i += 1;
  if (len === 0x81) {
    len = buf.readUInt16LE(i);
    i += 2;
  } else if (len === 0x82) {
    len = buf.readUInt32LE(i);
    i += 4;
  }
  if (!len || i + len > buf.length) return '';
  return buf.slice(i, i + len).toString('utf8');
}

function appleDateToUnix(appleDate) {
  const n = Number(appleDate || 0);
  if (!n) return Math.floor(Date.now() / 1000);
  // Nanoseconds since 2001 on modern macOS; seconds on ancient installs.
  const secs = n > 1e12 ? n / 1e9 : n;
  return Math.floor(secs + APPLE_EPOCH_OFFSET_S);
}

/** chat.db message.date (Apple epoch; ns on modern macOS, s on ancient
 *  installs) -> unix MILLISECONDS, the unit lastSyncAt already uses. Returns
 *  null for empty/zero/garbage: unlike appleDateToUnix this must never
 *  substitute "now", or an empty table would read as "texted just now". */
function appleDateToMs(appleDate) {
  const n = Number(appleDate);
  if (!Number.isFinite(n) || n <= 0) return null;
  const secs = n > 1e12 ? n / 1e9 : n;
  return Math.floor((secs + APPLE_EPOCH_OFFSET_S) * 1000);
}

/** Parse `defaults read` output of the IDS/iMessage prefs into a signed-in
 *  hint. true = an account login or a non-empty alias list is present;
 *  false = the domain was readable but carries no account/alias at all;
 *  null = can't tell (empty/odd output). Pure, never throws. */
function signedInFromDefaults(text) {
  const t = String(text || '');
  if (!t.trim()) return null;
  // An account login: LoginAs = "x@y.com"; / "LoginAs" = "+1555...";
  if (/"?LoginAs"?\s*=\s*"?[^";\s()]+/i.test(t)) return true;
  // A non-empty alias array: Aliases = ( "x@y.com", ... ) / vettedAliases.
  const alias = /"?(?:[A-Za-z]*Aliases)"?\s*=\s*\(([^)]*)\)/gi;
  let m;
  let sawAliasKey = false;
  while ((m = alias.exec(t))) {
    sawAliasKey = true;
    if (/[@+]|\d{6,}/.test(m[1])) return true;
  }
  if (sawAliasKey) return false;
  // Accounts = {}; (signed out) vs Accounts = { ... } handled above.
  if (/"?Accounts"?\s*=\s*[{(]\s*[})]/.test(t)) return false;
  return null;
}

function defaultsRead(domain) {
  return new Promise((resolve) => {
    execFile('/usr/bin/defaults', ['read', domain], { timeout: 5000, maxBuffer: 4 * 1024 * 1024 },
      (err, stdout) => resolve(err ? '' : String(stdout || '')));
  });
}

/** Best cheap signal for "Messages is signed in to iMessage": the IDS
 *  account prefs. Reads two domains (newer and older macOS layouts) and
 *  takes the first definite answer. null when neither says. Never throws. */
async function probeSignedIn() {
  try {
    let verdict = null;
    for (const d of ['com.apple.ids.service.com.apple.madrid', 'com.apple.madrid']) {
      const v = signedInFromDefaults(await defaultsRead(d));
      if (v === true) return true;
      if (v === false) verdict = false;
    }
    return verdict;
  } catch (_e) {
    return null;
  }
}

/** Days between newestMessageAt and now, floored; null when unknown. */
function staleDays(newestMessageAt, now = Date.now()) {
  const n = Number(newestMessageAt);
  if (!Number.isFinite(n) || n <= 0) return null;
  return Math.max(0, Math.floor((now - n) / 86400000));
}

function normBody(s) {
  return String(s || '').replace(/\s+/g, ' ').trim().toLowerCase();
}

/** AppleScript send. Body/target arrive as argv — never spliced into the
 *  script — so quoting in the message can't break out. */
function osaSend(body, { chatGuid, handle }) {
  const script = chatGuid
    ? [
        'on run argv',
        'set theBody to item 1 of argv',
        'set theChat to item 2 of argv',
        'tell application "Messages"',
        'send theBody to chat id theChat',
        'end tell',
        'end run'
      ].join('\n')
    : [
        'on run argv',
        'set theBody to item 1 of argv',
        'set theHandle to item 2 of argv',
        'tell application "Messages"',
        'set targetAccount to 1st account whose service type = iMessage',
        'set theBuddy to participant theHandle of targetAccount',
        'send theBody to theBuddy',
        'end tell',
        'end run'
      ].join('\n');
  return new Promise((resolve, reject) => {
    execFile(
      '/usr/bin/osascript',
      ['-e', script, '--', body, chatGuid || handle],
      { timeout: 20000 },
      (err, _stdout, stderr) => {
        if (err) reject(new Error(String(stderr || err.message).trim()));
        else resolve();
      }
    );
  });
}

class IMessageRelay extends EventEmitter {
  constructor() {
    super();
    this.running = false;
    this.lastError = null;
    this.lastSyncAt = null;
    this.timer = null;
    this.ownHandles = new Set();
    this.recentSends = []; // [{norm, at}] → tag echo_sent on our own relayed rows
    this._busy = false;
    // Automation -> Messages, from EVIDENCE: macOS offers no way to ask
    // without raising the prompt, so the setup check (setup_check.js) reads
    // what the last real send proved. null = no send yet, can't tell.
    this.automation = null;
    // Liveness: newest chat.db row (unix ms) and the IDS
    // signed-in hint. null = not known yet, never "fine".
    this.newestMessageAt = null;
    this.signedIn = null;
    this._newestCheckedAt = 0;
    this._signinCheckedAt = 0;
  }

  status() {
    return {
      running: this.running,
      supported: process.platform === 'darwin',
      lastError: this.lastError,
      lastSyncAt: this.lastSyncAt,
      newestMessageAt: this.newestMessageAt,
      signedIn: this.signedIn
    };
  }

  /** Throttled liveness reads; failures leave the last value and never
   *  propagate (a probe must not turn a working relay into an error). */
  async _probeLiveness() {
    const now = Date.now();
    if (now - this._newestCheckedAt >= NEWEST_EVERY_MS) {
      this._newestCheckedAt = now;
      try {
        const r = await sqlite('SELECT MAX(date) AS mx FROM message');
        const ms = appleDateToMs((r[0] || {}).mx);
        if (ms !== this.newestMessageAt) {
          this.newestMessageAt = ms;
          this._emitStatus();
        }
      } catch (_e) {
        /* chat.db unreadable is already reported via lastError */
      }
    }
    if (now - this._signinCheckedAt >= SIGNIN_EVERY_MS) {
      this._signinCheckedAt = now;
      const v = await probeSignedIn();
      if (v !== this.signedIn) {
        this.signedIn = v;
        this._emitStatus();
      }
    }
  }

  _log(line) {
    this.emit('log', line);
  }

  _emitStatus() {
    this.emit('status', this.status());
  }

  start() {
    if (process.platform !== 'darwin' || this.running) return;
    this.running = true;
    this.lastError = null;
    this._log('iMessage relay started.');
    const tick = () => this._tick();
    tick();
    this.timer = setInterval(tick, POLL_MS);
    this._emitStatus();
  }

  stop() {
    this.running = false;
    if (this.timer) {
      clearInterval(this.timer);
      this.timer = null;
    }
    this._emitStatus();
    this._log('iMessage relay stopped.');
  }

  async _tick() {
    if (this._busy || !this.running) return;
    const cfg = config.load();
    if (!cfg.secret) return; // not paired yet
    this._busy = true;
    try {
      await this._syncInbound(cfg);
      await this._drainOutbox(cfg);
      await this._probeLiveness();
      // Contact names for chat.db handles; never blocks the relay.
      require('./imessage_contacts').syncIfDue(cfg, sqlite, (l) => this._log(l));
      if (this.lastError) {
        this.lastError = null;
        this._emitStatus();
      }
      this.lastSyncAt = Date.now();
    } catch (e) {
      const msg = String((e && e.message) || e);
      const hint = /unable to open|authorization denied|not authorized/i.test(msg)
        ? 'Messages database not readable — grant Neo Full Disk Access ' +
          '(System Settings → Privacy & Security → Full Disk Access).'
        : msg;
      if (hint !== this.lastError) {
        this.lastError = hint;
        this._log('iMessage relay: ' + hint);
        this._emitStatus();
      }
    } finally {
      this._busy = false;
    }
  }

  async _loadOwnHandles() {
    // chat.account_login is like "E:alex@example.com" / "P:+12025550123" — the
    // signed-in account's own handles. A chat whose counterpart identifier
    // IS one of them is the self-chat (texting yourself = texting Neo).
    const rows = await sqlite('SELECT DISTINCT account_login FROM chat');
    this.ownHandles = new Set(
      rows
        .map((r) => String(r.account_login || '').replace(/^[A-Za-z]:/, '').trim().toLowerCase())
        .filter(Boolean)
    );
  }

  async _syncInbound(cfg) {
    const state = loadState();
    if (typeof state.lastRowId !== 'number') {
      const mx = await sqlite('SELECT COALESCE(MAX(ROWID),0) AS mx FROM message');
      state.lastRowId = Math.max(0, Number((mx[0] || {}).mx || 0) - BACKFILL_ROWS);
      saveState(state);
      this._log(`iMessage relay: first run — anchoring ${BACKFILL_ROWS} rows back.`);
    }
    if (!this.ownHandles.size) await this._loadOwnHandles();

    const rows = await sqlite(
      `SELECT m.ROWID AS rowid, m.guid, m.text,
              CASE WHEN m.text IS NULL OR m.text = ''
                   THEN hex(m.attributedBody) ELSE NULL END AS body_hex,
              m.is_from_me, m.date AS apple_date, m.service,
              h.id AS handle,
              c.guid AS chat_guid, c.chat_identifier,
              c.display_name AS chat_name, c.style AS chat_style
       FROM message m
       LEFT JOIN handle h ON m.handle_id = h.ROWID
       LEFT JOIN chat_message_join cmj ON cmj.message_id = m.ROWID
       LEFT JOIN chat c ON c.ROWID = cmj.chat_id
       WHERE m.ROWID > ${Number(state.lastRowId)}
       ORDER BY m.ROWID ASC LIMIT ${BATCH_ROWS}`
    );
    if (!rows.length) return;

    const cutoff = Date.now() - SENT_GUARD_MS;
    this.recentSends = this.recentSends.filter((s) => s.at > cutoff);
    const sentNorms = new Set(this.recentSends.map((s) => s.norm));

    const messages = [];
    for (const r of rows) {
      const body = (r.text && String(r.text).trim()) || textFromAttributedBody(r.body_hex);
      if (!body || !r.guid) continue;
      const ident = String(r.chat_identifier || '').trim().toLowerCase();
      messages.push({
        guid: r.guid,
        chat_guid: r.chat_guid || '',
        chat_identifier: r.chat_identifier || '',
        chat_name: r.chat_name || '',
        handle: r.handle || '',
        is_from_me: !!r.is_from_me,
        is_group: Number(r.chat_style) === 43,
        is_self_chat: !!ident && this.ownHandles.has(ident),
        service: r.service || '',
        text: body,
        ts: appleDateToUnix(r.apple_date),
        // Our own osascript send echoing back off chat.db — the server must
        // not treat it as a fresh self-chat instruction.
        echo_sent: !!r.is_from_me && sentNorms.has(normBody(body))
      });
    }

    const maxRow = rows[rows.length - 1].rowid;
    if (messages.length) {
      const res = await fetch(
        require('./server').base(cfg) + '/api/desktop/imessage/inbound',
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ secret: cfg.secret, messages }),
          signal: AbortSignal.timeout(20000)
        }
      );
      if (res.status !== 200) {
        throw new Error('inbound relay HTTP ' + res.status);
      }
      const data = await res.json().catch(() => ({}));
      if (data.new) {
        this._log(`iMessage relay: ${data.new} new message(s) synced` +
          (data.dispatched ? `, ${data.dispatched} Neo turn(s)` : '') + '.');
      }
    }
    // Advance the anchor ONLY after a successful post (or nothing to post),
    // so a failed relay retries the same window next tick.
    state.lastRowId = maxRow;
    saveState(state);
  }

  async _drainOutbox(cfg) {
    const acks = this._pendingAcks || [];
    const res = await fetch(
      require('./server').base(cfg) + '/api/desktop/imessage/outbox',
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ secret: cfg.secret, ack: acks }),
        signal: AbortSignal.timeout(20000)
      }
    );
    if (res.status !== 200) throw new Error('outbox poll HTTP ' + res.status);
    this._pendingAcks = [];
    const data = await res.json().catch(() => ({}));
    for (const item of data.outbox || []) {
      try {
        await osaSend(String(item.body || ''), {
          chatGuid: item.chat_guid || '',
          handle: item.handle || ''
        });
        this.automation = 'granted';
        this.recentSends.push({ norm: normBody(item.body), at: Date.now() });
        this._pendingAcks.push({ id: item.id, ok: true });
        this._log(`iMessage relay: sent outbox #${item.id}.`);
      } catch (e) {
        const msg = String((e && e.message) || e);
        this._pendingAcks.push({ id: item.id, ok: false, error: msg });
        this._log(`iMessage relay: send #${item.id} failed — ${msg}`);
        if (/not authorized|1743|-1743/.test(msg)) {
          this.automation = 'denied';
          this.lastError =
            'Messages automation blocked — allow Neo → Messages in ' +
            'System Settings → Privacy & Security → Automation.';
          this._emitStatus();
        }
      }
    }
    // Push acks promptly so the row doesn't sit "pending" a whole tick.
    if (this._pendingAcks.length) {
      await fetch(
        require('./server').base(cfg) + '/api/desktop/imessage/outbox',
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ secret: cfg.secret, ack: this._pendingAcks }),
          signal: AbortSignal.timeout(20000)
        }
      ).then(() => {
        this._pendingAcks = [];
      }).catch(() => {
        /* retried next tick */
      });
    }
  }
}

module.exports = {
  IMessageRelay, textFromAttributedBody, appleDateToUnix,
  appleDateToMs, signedInFromDefaults, staleDays
};

// Standalone debug: `node imessage.js`
if (require.main === module) {
  const r = new IMessageRelay();
  r.on('log', (l) => console.log('[imessage]', l));
  r.on('status', (s) => console.log('[status]', JSON.stringify(s)));
  r.start();
  process.on('SIGINT', () => {
    r.stop();
    process.exit(0);
  });
}
