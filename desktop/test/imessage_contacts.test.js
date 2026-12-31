'use strict';
// node --test desktop/test/imessage_contacts.test.js  (wrapped by
// neo/web/tests/test_imessage_contacts.py).
const test = require('node:test');
const assert = require('node:assert');
const path = require('path');
const C = require(path.join(__dirname, '..', 'imessage_contacts.js'));

test('10-digit US numbers get +1, formatting is stripped', () => {
  assert.strictEqual(C.normPhone('(415) 555-0123'), '+14155550123');
  assert.strictEqual(C.normPhone('415.555.0123'), '+14155550123');
  assert.strictEqual(C.normPhone('1 415 555 0123'), '+14155550123');
  assert.strictEqual(C.normPhone('+1 (415) 555-0123'), '+14155550123');
});

test('international numbers keep their country code', () => {
  assert.strictEqual(C.normPhone('+44 20 7946 0958'), '+442079460958');
  assert.strictEqual(C.normPhone('0044 20 7946 0958'), '+442079460958');
});

test('extensions are dropped, empty input is empty', () => {
  assert.strictEqual(C.normPhone('415-555-0123 x12'), '+14155550123');
  assert.strictEqual(C.normPhone('415-555-0123;ext=9'), '+14155550123');
  assert.strictEqual(C.normPhone(''), '');
  assert.strictEqual(C.normPhone(null), '');
  assert.strictEqual(C.normPhone('call me'), '');
});

test('short codes stay digits so both sides of the join agree', () => {
  assert.strictEqual(C.handleKey('72975'), '72975');
});

test('emails are lowercased, phones normalized', () => {
  assert.strictEqual(C.handleKey(' Alex@Example.COM '), 'alex@example.com');
  assert.strictEqual(C.handleKey('+14155550123'), '+14155550123');
});

test('display name prefers first+last, then nickname, then org', () => {
  assert.strictEqual(C.displayName({ first: 'Sam', last: 'Lee' }), 'Sam Lee');
  assert.strictEqual(C.displayName({ last: 'Lee' }), 'Lee');
  assert.strictEqual(C.displayName({ nick: 'Sammy', org: 'Acme' }), 'Sammy');
  assert.strictEqual(C.displayName({ org: 'Acme Bike Shop' }), 'Acme Bike Shop');
  assert.strictEqual(C.displayName({}), '');
});

test('only handles that appear in chat.db are uploaded, keyed raw', () => {
  const ab = [
    { first: 'Sam', last: 'Lee', value: '(415) 555-0123' },
    { first: 'Alex', value: 'ALEX@example.com' },
    { first: 'Never', last: 'Texted', value: '212-555-0199' },
    { org: '', value: '650-555-0100' } // no name: skipped
  ];
  const out = C.buildNameMap(ab, ['+14155550123', 'alex@example.com', '+16505550100', '+13105550142']);
  assert.deepStrictEqual(out, [
    { handle: '+14155550123', name: 'Sam Lee' },
    { handle: 'alex@example.com', name: 'Alex' }
  ]);
  assert.ok(!JSON.stringify(out).includes('Never'));
});

function harness(over = {}) {
  let t = 1_000_000;
  const posts = [];
  const mt = { '/ab/a.abcddb': 1 };
  let handleCount = 2;
  const s = new C.ContactsSync({
    listDbs: () => Object.keys(mt),
    mtime: (p) => mt[p],
    abSqlite: async () => [{ first: 'Sam', last: 'Lee', value: '4155550123' }],
    chatSqlite: async (sql) => (/COUNT/.test(sql) ? [{ n: handleCount }] : [{ id: '+14155550123' }]),
    post: async (_cfg, contacts) => { posts.push(contacts); },
    now: () => t,
    ...over
  });
  return {
    s, posts, mt,
    advance: (ms) => { t += ms; },
    setHandles: (n) => { handleCount = n; }
  };
}

test('first sync uploads; an unchanged map is not re-uploaded', async () => {
  const h = harness();
  assert.strictEqual(await h.s.syncIfDue({}), 1);
  assert.deepStrictEqual(h.posts[0], [{ handle: '+14155550123', name: 'Sam Lee' }]);
  h.advance(7 * 60 * 60 * 1000); // past the 6 h rebuild, same map
  assert.strictEqual(await h.s.syncIfDue({}), 0);
  assert.strictEqual(h.posts.length, 1);
});

test('no rebuild inside 6 h unless a db mtime / handle count changes', async () => {
  let builds = 0;
  const h = harness({ abSqlite: async () => { builds++; return []; } });
  await h.s.syncIfDue({});
  h.advance(10 * 60 * 1000);
  await h.s.syncIfDue({});
  assert.strictEqual(builds, 1, 'nothing changed: no rebuild');
  h.mt['/ab/a.abcddb'] = 2;
  h.advance(10 * 60 * 1000);
  await h.s.syncIfDue({});
  assert.strictEqual(builds, 2, 'mtime changed: rebuilt');
  h.setHandles(3);
  h.advance(60 * 1000); // under the 5 min floor
  await h.s.syncIfDue({});
  assert.strictEqual(builds, 2, 'changes inside 5 min are coalesced');
});

test('a failed upload never throws and is retried next window', async () => {
  let fail = true;
  const h = harness({ post: async () => { if (fail) throw new Error('HTTP 502'); } });
  assert.strictEqual(await h.s.syncIfDue({}), 0);
  fail = false;
  h.advance(61 * 1000);
  assert.strictEqual(await h.s.syncIfDue({}), 1);
});

test('a Mac with no Contacts db uploads nothing', async () => {
  const h = harness({ listDbs: () => [] });
  assert.strictEqual(await h.s.syncIfDue({}), 0);
  assert.strictEqual(h.posts.length, 0);
});

test('relay hook is fire-and-forget and imessage.js stays minimal', () => {
  const src = require('fs').readFileSync(path.join(__dirname, '..', 'imessage.js'), 'utf8');
  const hits = src.split('\n').filter((l) => l.includes('imessage_contacts'));
  assert.strictEqual(hits.length, 1);
  assert.ok(!/await\s+require\('\.\/imessage_contacts'\)/.test(src));
});
