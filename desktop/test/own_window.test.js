'use strict';
// node --test desktop/test/own_window.test.js  (wrapped by neo/web/tests/test_desktop_own_window.py)
const test = require('node:test');
const assert = require('node:assert');
const { fromWindow, stayOnOwnPage } = require('../own_window.js');

const wc = { mainFrame: {} };
const settings = { isDestroyed: () => false, webContents: wc };
const own = { sender: wc, senderFrame: wc.mainFrame };

test('the window itself is answered, with its arguments', () => {
  assert.strictEqual(fromWindow(() => settings, (_e, a, b) => a + b)(own, 2, 3), 5);
});

test('another window, a frame inside, or a closed window is refused', () => {
  let ran = 0;
  const h = (w) => fromWindow(() => w, () => { ran += 1; });
  const site = { mainFrame: {} };
  assert.throws(() => h(settings)({ sender: site, senderFrame: site.mainFrame }), /Not allowed/);
  assert.throws(() => h(settings)({ sender: wc, senderFrame: {} }), /Not allowed/);
  assert.throws(() => h(settings)({ sender: wc, senderFrame: null }), /Not allowed/);
  assert.throws(() => h(null)(own), /Not allowed/);
  assert.throws(() => h({ isDestroyed: () => true, webContents: wc })(own), /Not allowed/);
  assert.strictEqual(ran, 0);
});

test('a small window never leaves its own page and opens no other', () => {
  const on = {};
  let opener;
  stayOnOwnPage({ webContents: {
    setWindowOpenHandler: (fn) => { opener = fn; },
    on: (event, fn) => { on[event] = fn; }
  } });
  assert.deepStrictEqual(opener({ url: 'https://a.example' }), { action: 'deny' });
  for (const event of ['will-navigate', 'will-frame-navigate', 'will-redirect']) {
    let stopped = false;
    on[event]({ preventDefault: () => { stopped = true; } }, 'https://a.example');
    assert.ok(stopped, event);
  }
});
