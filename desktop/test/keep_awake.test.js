'use strict';
// node --test desktop/test/keep_awake.test.js  (wrapped by
// neo/web/tests/test_desktop_keep_awake.py).
const test = require('node:test');
const assert = require('node:assert');
const http = require('http');
const crypto = require('crypto');
const { EventEmitter } = require('events');
const path = require('path');
const { KeepAwake } = require(path.join(__dirname, '..', 'keep_awake.js'));
const { CdpGate } = require(path.join(__dirname, '..', 'cdp_gate.js'));

function fakeBlocker() {
  const b = { started: [], stopped: [], live: new Set(), next: 7 };
  b.start = (type) => { const id = b.next++; b.started.push(type); b.live.add(id); return id; };
  b.stop = (id) => { b.stopped.push(id); b.live.delete(id); };
  b.isStarted = (id) => b.live.has(id);
  return b;
}

function fakeTimers() {
  const t = { list: [] };
  t.set = (fn, ms) => { const h = { fn, ms, cleared: false }; t.list.push(h); return h; };
  t.clear = (h) => { if (h) h.cleared = true; };
  t.fire = (h) => { if (!h.cleared) h.fn(); };
  return t;
}

function make(extra) {
  const b = fakeBlocker();
  const t = fakeTimers();
  const k = new KeepAwake(Object.assign({ blocker: b, setTimer: t.set, clearTimer: t.clear, maxHoldMs: 1000 }, extra));
  return { b, t, k };
}

test('first attach starts prevent-display-sleep once; last detach stops it', () => {
  const { b, k } = make();
  k.acquire('a');
  k.acquire('b');
  assert.deepStrictEqual(b.started, ['prevent-display-sleep']);
  assert.strictEqual(k.count, 2);
  k.release('a');
  assert.strictEqual(k.active, true);
  assert.deepStrictEqual(b.stopped, []);
  k.release('b');
  assert.strictEqual(k.active, false);
  assert.deepStrictEqual(b.stopped, [7]);
  assert.strictEqual(b.live.size, 0);
});

test('re-acquiring the same key does not double count', () => {
  const { b, k } = make();
  k.acquire('a');
  k.acquire('a');
  assert.strictEqual(k.count, 1);
  k.release('a');
  assert.strictEqual(k.active, false);
  assert.deepStrictEqual(b.stopped, [7]);
});

test('an unknown or repeated release never underflows the count', () => {
  const { b, k } = make();
  k.release('ghost');
  assert.deepStrictEqual(b.stopped, []);
  k.acquire('a');
  k.acquire('b');
  k.release('a');
  k.release('a');
  assert.strictEqual(k.active, true, 'a double release of a must not release b');
  assert.strictEqual(k.count, 1);
  k.release('b');
  k.acquire('c');
  assert.deepStrictEqual(b.started, ['prevent-display-sleep', 'prevent-display-sleep']);
  assert.strictEqual(k.active, true);
});

test('a hold that never detaches expires after maxHoldMs (safety timeout)', () => {
  const { b, t, k } = make();
  k.acquire('a');
  assert.strictEqual(t.list[0].ms, 1000);
  t.fire(t.list[0]);
  assert.strictEqual(k.count, 0);
  assert.strictEqual(k.active, false);
  assert.deepStrictEqual(b.stopped, [7]);
});

test('a re-acquired key is not dropped by its old timer', () => {
  const { t, k } = make();
  k.acquire('a');
  const first = t.list[0];
  k.acquire('a');
  assert.strictEqual(first.cleared, true, 'the old timer is cleared on re-acquire');
  first.cleared = false; // even if the old timer still fires
  t.fire(first);
  assert.strictEqual(k.count, 1);
  assert.strictEqual(k.active, true);
});

test('the safety timeout defaults to two hours', () => {
  const k = new KeepAwake({ blocker: fakeBlocker() });
  assert.strictEqual(k.maxHoldMs, 2 * 60 * 60 * 1000);
  k.releaseAll();
});

test('releaseAll drops every hold and stops the blocker', () => {
  const { b, t, k } = make();
  k.acquire('a');
  k.acquire('b');
  k.releaseAll();
  assert.strictEqual(k.count, 0);
  assert.deepStrictEqual(b.stopped, [7]);
  assert.ok(t.list.every((h) => h.cleared));
});

test('the display gets one wake nudge per idle->active edge', () => {
  let wakes = 0;
  const { k } = make({ wake: () => { wakes++; } });
  k.acquire('a');
  k.acquire('b');
  assert.strictEqual(wakes, 1);
  k.releaseAll();
  k.acquire('c');
  assert.strictEqual(wakes, 2);
});

test('a blocker that throws never throws into the caller', () => {
  const lines = [];
  const k = new KeepAwake({ blocker: { start() { throw new Error('nope'); }, stop() {} }, log: (l) => lines.push(l) });
  k.acquire('a');
  assert.strictEqual(k.active, false);
  k.release('a');
  assert.ok(lines.some((l) => /nope/.test(l)));
});

test('no blocker (non-Electron) is a quiet no-op', () => {
  const k = new KeepAwake({});
  k.acquire('a');
  k.release('a');
  assert.strictEqual(k.active, false);
});

// ---- the gate reports attach/detach of each CDP client ----

function stubMux() {
  return {
    closed: false,
    createClient() {
      const c = new EventEmitter();
      c.send = () => {};
      c.close = () => {};
      return c;
    }
  };
}

function upgrade(port, token, wsPath) {
  return new Promise((resolve, reject) => {
    const req = http.request({
      host: '127.0.0.1', port, path: wsPath,
      headers: {
        Connection: 'Upgrade', Upgrade: 'websocket',
        'Sec-WebSocket-Version': '13',
        'Sec-WebSocket-Key': crypto.randomBytes(16).toString('base64'),
        Authorization: `Bearer ${token}`
      }
    });
    req.on('upgrade', (_res, socket) => resolve(socket));
    req.on('response', (res) => reject(new Error(`HTTP ${res.statusCode}`)));
    req.on('error', reject);
    req.end();
  });
}

const wait = (ms) => new Promise((r) => setTimeout(r, ms));

test('CdpGate emits session open on attach and close on detach, feeding KeepAwake', { timeout: 5000 }, async () => {
  const gate = new CdpGate({ mux: stubMux(), token: 'tok' });
  const port = await gate.listen(0);
  const { b, k } = make({ setTimer: undefined, clearTimer: undefined, maxHoldMs: 60000 });
  const events = [];
  gate.on('session', (e) => {
    events.push(e.open);
    if (e.open) k.acquire(e.id); else k.release(e.id);
  });
  let s1 = null;
  let s2 = null;
  try {
    s1 = await upgrade(port, 'tok', gate.browserPath);
    s2 = await upgrade(port, 'tok', gate.browserPath);
    await wait(50);
    assert.deepStrictEqual(events, [true, true]);
    assert.strictEqual(k.count, 2);
    assert.strictEqual(b.started.length, 1);
    s1.destroy();
    await wait(100);
    assert.strictEqual(k.active, true);
    s2.destroy();
    await wait(100);
    assert.deepStrictEqual(events, [true, true, false, false]);
    assert.strictEqual(k.active, false);
    assert.strictEqual(b.stopped.length, 1);
  } finally {
    for (const s of [s1, s2]) if (s) s.destroy();
    k.releaseAll();
    await gate.close();
  }
});

test('an unauthorized upgrade is not a session', { timeout: 5000 }, async () => {
  const gate = new CdpGate({ mux: stubMux(), token: 'tok' });
  const port = await gate.listen(0);
  const events = [];
  gate.on('session', (e) => events.push(e));
  try {
    await assert.rejects(upgrade(port, 'wrong', gate.browserPath));
    assert.deepStrictEqual(events, []);
  } finally {
    await gate.close();
  }
});

test('closing the gate detaches every session', { timeout: 5000 }, async () => {
  const gate = new CdpGate({ mux: stubMux(), token: 'tok' });
  const port = await gate.listen(0);
  const open = new Set();
  gate.on('session', (e) => { if (e.open) open.add(e.id); else open.delete(e.id); });
  const s = await upgrade(port, 'tok', gate.browserPath);
  try {
    await wait(30);
    assert.strictEqual(open.size, 1);
    await gate.close();
    assert.strictEqual(open.size, 0);
  } finally {
    s.destroy();
    await gate.close();
  }
});
