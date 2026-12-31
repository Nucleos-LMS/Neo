'use strict';
// node --test desktop/test/imessage_liveness.test.js (wrapped by
// neo/web/tests/test_imessage_relay_presence.py). The relay said
// "running, no error" for six days while Messages was signed into the wrong
// Apple account and chat.db got no rows.
const test = require('node:test');
const assert = require('node:assert');
const path = require('path');
const { appleDateToMs, signedInFromDefaults, staleDays } =
  require(path.join(__dirname, '..', 'imessage.js'));

test('apple epoch ns converts to unix ms', () => {
  // 2026-12-14T00:00:00Z = unix 1797206400 → apple 819 m s after 2001.
  const appleNs = (1797206400 - 978307200) * 1e9;
  assert.strictEqual(appleDateToMs(appleNs), 1797206400000);
});

test('apple epoch seconds (ancient installs) also convert', () => {
  assert.strictEqual(appleDateToMs(1797206400 - 978307200), 1797206400000);
});

test('an empty table is unknown, never "now"', () => {
  for (const v of [null, undefined, 0, '', 'x', -5]) {
    assert.strictEqual(appleDateToMs(v), null, String(v));
  }
});

test('LoginAs means signed in', () => {
  const out = '{\n    Accounts = {\n        "ABC" = {\n            LoginAs = "owner@example.com";\n        };\n    };\n}';
  assert.strictEqual(signedInFromDefaults(out), true);
});

test('a non-empty alias list means signed in', () => {
  assert.strictEqual(signedInFromDefaults('{ vettedAliases = ( "+15555550123" ); }'), true);
});

test('empty aliases / empty accounts mean signed out', () => {
  assert.strictEqual(signedInFromDefaults('{ Aliases = ( ); }'), false);
  assert.strictEqual(signedInFromDefaults('{ Accounts = { }; }'), false);
});

test('unreadable or unrelated output is unknown, never a guess', () => {
  assert.strictEqual(signedInFromDefaults(''), null);
  assert.strictEqual(signedInFromDefaults(null), null);
  assert.strictEqual(signedInFromDefaults('{ CloudKitSyncingEnabled = 1; }'), null);
});

test('staleDays floors whole days and tolerates unknown', () => {
  const now = Date.UTC(2026, 11, 20);
  assert.strictEqual(staleDays(Date.UTC(2026, 11, 14), now), 6);
  assert.strictEqual(staleDays(now - 3600e3, now), 0);
  assert.strictEqual(staleDays(null, now), null);
});
