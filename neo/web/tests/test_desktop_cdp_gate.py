"""desktop/cdp_gate.js: the authenticated front door to the bridge's Chrome.

The desktop app (0.8.0+) runs its Chrome with --remote-debugging-pipe, so
Chrome has NO TCP port. cdp_gate.js is the only way in: a loopback HTTP/WS
server that demands ``Authorization: Bearer <token>`` and multiplexes every
client onto the one pipe, each on its own browser session.

These drive the REAL cdp_gate.js under node with a fake pipe (no browser):

  * missing / wrong token -> 401 on HTTP, 401 and a closed socket on the WS
    upgrade, and not one CDP byte crosses the pipe;
  * the right token is accepted (HTTP and a real 101 upgrade);
  * the multiplexer rewrites ids to a global counter and maps them back,
    routes events by sessionId, learns child sessions from attachedToTarget;
  * client A cannot address client B's session (top level or in params);
  * a client's sessions are detached when it goes away.

The real-Chromium proof lives in test_desktop_cdp_gate_integration.py.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
GATE_JS = REPO / "desktop" / "cdp_gate.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None or not GATE_JS.exists(),
    reason="node (or desktop/cdp_gate.js) not available",
)

PRELUDE = r"""
const { EventEmitter } = require('events');
const http = require('http');
const net = require('net');
const crypto = require('crypto');
const G = require(process.env.GATE_JS);

// A fake Chrome on the far side of the pipe. It records every message the
// multiplexer writes and answers the handful of methods the tests use.
class FakePipe extends EventEmitter {
  constructor() { super(); this.sent = []; this.nextSession = 1; this.closed = false; }
  send(obj) {
    this.sent.push(obj);
    setImmediate(() => this.answer(obj));
    return true;
  }
  reply(m) { setImmediate(() => this.emit('message', m)); }
  answer(m) {
    const base = { id: m.id };
    if (m.sessionId) base.sessionId = m.sessionId;
    switch (m.method) {
      case 'Target.attachToBrowserTarget':
        return this.reply({ ...base, result: { sessionId: 'B' + (this.nextSession++) } });
      case 'Target.attachToTarget':
        return this.reply({ ...base, result: { sessionId: 'P' + (this.nextSession++) } });
      case 'Browser.getVersion':
        return this.reply({ ...base, result: { product: 'Fake/1', protocolVersion: '1.3',
          userAgent: 'ua', jsVersion: 'v8', revision: 'r' } });
      case 'Target.getTargets':
        return this.reply({ ...base, result: { targetInfos: [
          { targetId: 'T1', type: 'page', title: 't', url: 'about:blank' }] } });
      default:
        return this.reply({ ...base, result: { echo: m.method } });
    }
  }
}

function req(port, path, headers) {
  return new Promise((resolve) => {
    const r = http.request({ host: '127.0.0.1', port, path, headers: headers || {} }, (res) => {
      let b = ''; res.on('data', (d) => (b += d));
      res.on('end', () => resolve({ status: res.statusCode, body: b }));
    });
    r.on('error', (e) => resolve({ status: 0, body: String(e) }));
    r.end();
  });
}

// Raw upgrade: returns everything the server wrote and whether it closed.
function rawUpgrade(port, path, extra) {
  return new Promise((resolve) => {
    const s = net.connect(port, '127.0.0.1');
    let got = '';
    const key = crypto.randomBytes(16).toString('base64');
    s.on('connect', () => s.write(
      `GET ${path} HTTP/1.1\r\nHost: 127.0.0.1:${port}\r\nUpgrade: websocket\r\n` +
      `Connection: Upgrade\r\nSec-WebSocket-Key: ${key}\r\nSec-WebSocket-Version: 13\r\n` +
      (extra || '') + '\r\n'));
    s.on('data', (d) => { got += d.toString('latin1'); });
    let closed = false;
    s.on('close', () => { closed = true; resolve({ got, closed }); });
    setTimeout(() => { if (!closed) { s.destroy(); resolve({ got, closed: false }); } }, 800);
  });
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
"""


def _run(body: str) -> dict:
    out = subprocess.run(
        ["node", "-e", PRELUDE + "\n(async () => {\n" + body + "\n})().catch((e) => {"
         " console.log(JSON.stringify({fatal: String(e && e.stack || e)})); process.exit(1); });"],
        capture_output=True, text=True, timeout=60,
        env={"GATE_JS": str(GATE_JS), "PATH": f"{Path(shutil.which('node')).parent}:/usr/bin:/bin"},
    )
    lines = [ln for ln in out.stdout.splitlines() if ln.startswith("{")]
    assert lines, f"no verdict; stdout={out.stdout!r} stderr={out.stderr!r}"
    res = json.loads(lines[-1])
    assert "fatal" not in res, res["fatal"]
    return res


GATE_SETUP = r"""
const pipe = new FakePipe();
const mux = new G.Multiplexer(pipe);
const token = G.mintToken();
const gate = new G.CdpGate({ mux, token });
const port = await gate.listen(0);
"""


def test_token_is_32_random_bytes_base64url():
    r = _run(r"""
const a = G.mintToken(), b = G.mintToken();
console.log(JSON.stringify({ a, b, len: Buffer.from(a, 'base64url').length }));
""")
    assert r["a"] != r["b"]
    assert r["len"] == 32
    assert set(r["a"]) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


def test_http_refuses_missing_and_wrong_token_without_touching_the_pipe():
    r = _run(GATE_SETUP + r"""
const none = await req(port, '/json/version');
const wrong = await req(port, '/json/version', { Authorization: 'Bearer ' + G.mintToken() });
const basic = await req(port, '/json/list', { Authorization: 'Basic ' + token });
const bare = await req(port, '/json/list', { Authorization: token });
const sentBefore = pipe.sent.length;
const ok = await req(port, '/json/version', { Authorization: 'Bearer ' + token,
  'X-Forwarded-Host': 'abc.example.test', 'X-Forwarded-Proto': 'https' });
const list = await req(port, '/json/list/', { Authorization: 'Bearer ' + token });
await gate.close();
console.log(JSON.stringify({ none: none.status, wrong: wrong.status, basic: basic.status,
  bare: bare.status, sentBefore, ok: ok.status, okBody: JSON.parse(ok.body),
  list: list.status, listBody: JSON.parse(list.body), noneBody: none.body }));
""")
    assert (r["none"], r["wrong"], r["basic"], r["bare"]) == (401, 401, 401, 401)
    assert r["sentBefore"] == 0, "an unauthorized request reached Chrome"
    assert "Fake" not in r["noneBody"]
    assert r["ok"] == 200
    ws = r["okBody"]["webSocketDebuggerUrl"]
    assert ws.startswith("wss://abc.example.test/devtools/browser/")
    assert r["list"] == 200 and r["listBody"][0]["id"] == "T1"


def test_ws_upgrade_refused_without_token_and_accepted_with_it():
    r = _run(GATE_SETUP + r"""
const path = gate.browserPath;
const none = await rawUpgrade(port, path, '');
const wrong = await rawUpgrade(port, path, `Authorization: Bearer ${G.mintToken()}\r\n`);
const sentAfterRefusals = pipe.sent.length;
const right = await rawUpgrade(port, path, `Authorization: Bearer ${token}\r\n`);
const wrongPath = await rawUpgrade(port, '/devtools/browser/nope',
  `Authorization: Bearer ${token}\r\n`);
await gate.close();
console.log(JSON.stringify({ none, wrong, right, wrongPath, sentAfterRefusals }));
""")
    for k in ("none", "wrong"):
        assert r[k]["got"].startswith("HTTP/1.1 401"), r[k]
        assert "101" not in r[k]["got"]
        assert r[k]["closed"] is True
    assert r["sentAfterRefusals"] == 0
    assert r["right"]["got"].startswith("HTTP/1.1 101 Switching Protocols")
    assert r["wrongPath"]["got"].startswith("HTTP/1.1 404")


def test_multiplexer_rewrites_ids_and_routes_by_session():
    r = _run(r"""
const pipe = new FakePipe();
const mux = new G.Multiplexer(pipe);
const gotA = [], gotB = [];
const A = mux.createClient((m) => gotA.push(m));
const B = mux.createClient((m) => gotB.push(m));
// Both clients use id 1: the pipe must see two distinct ids.
A.send(JSON.stringify({ id: 1, method: 'Browser.getVersion' }));
B.send(JSON.stringify({ id: 1, method: 'Browser.getVersion' }));
await A.ready; await B.ready; await sleep(30);
const pipeIds = pipe.sent.filter((m) => m.method === 'Browser.getVersion').map((m) => m.id);
const pipeSessions = pipe.sent.filter((m) => m.method === 'Browser.getVersion').map((m) => m.sessionId);
// A attaches to a page; the attach result's session belongs to A.
A.send({ id: 2, method: 'Target.attachToTarget', params: { targetId: 'T1', flatten: true } });
await sleep(30);
const pageSession = gotA.find((m) => m.id === 2).result.sessionId;
// Auto-attach event on A's browser session teaches the mux a child session.
pipe.emit('message', { method: 'Target.attachedToTarget', sessionId: A.browserSession,
  params: { sessionId: 'CHILD', targetInfo: { targetId: 'T9', type: 'page' } } });
pipe.emit('message', { method: 'Page.loadEventFired', sessionId: 'CHILD', params: {} });
pipe.emit('message', { method: 'Page.loadEventFired', sessionId: pageSession, params: {} });
A.send({ id: 3, method: 'Runtime.evaluate', sessionId: 'CHILD', params: {} });
await sleep(30);
console.log(JSON.stringify({ gotA, gotB, pipeIds, pipeSessions,
  aBrowser: A.browserSession, bBrowser: B.browserSession, pageSession }));
""")
    assert len(set(r["pipeIds"])) == 2
    assert set(r["pipeSessions"]) == {r["aBrowser"], r["bBrowser"]}
    assert r["aBrowser"] != r["bBrowser"]
    a1 = [m for m in r["gotA"] if m.get("id") == 1]
    b1 = [m for m in r["gotB"] if m.get("id") == 1]
    assert len(a1) == 1 and len(b1) == 1
    # A response to an un-sessioned request comes back un-sessioned.
    assert "sessionId" not in a1[0] and "sessionId" not in b1[0]
    # The attachedToTarget event arrives at A without A's browser sessionId.
    att = [m for m in r["gotA"] if m.get("method") == "Target.attachedToTarget"]
    assert att and "sessionId" not in att[0]
    loads = [m for m in r["gotA"] if m.get("method") == "Page.loadEventFired"]
    assert {m["sessionId"] for m in loads} == {"CHILD", r["pageSession"]}
    a3 = [m for m in r["gotA"] if m.get("id") == 3]
    assert a3 and a3[0]["sessionId"] == "CHILD" and "error" not in a3[0]
    # B saw none of A's traffic.
    assert not [m for m in r["gotB"] if m.get("method")]
    assert all(m.get("id") == 1 for m in r["gotB"])


def test_client_cannot_address_another_clients_session():
    r = _run(r"""
const pipe = new FakePipe();
const mux = new G.Multiplexer(pipe);
const gotA = [], gotB = [];
const A = mux.createClient((m) => gotA.push(m));
const B = mux.createClient((m) => gotB.push(m));
await A.ready; await B.ready;
A.send({ id: 7, method: 'Target.attachToTarget', params: { targetId: 'T1', flatten: true } });
await sleep(30);
const aPage = gotA.find((m) => m.id === 7).result.sessionId;
const before = pipe.sent.length;
B.send({ id: 1, method: 'Runtime.evaluate', sessionId: aPage, params: { expression: '1' } });
B.send({ id: 2, method: 'Runtime.evaluate', sessionId: A.browserSession, params: {} });
B.send({ id: 3, method: 'Target.detachFromTarget', params: { sessionId: aPage } });
B.send({ id: 4, method: 'Target.sendMessageToTarget', params: { sessionId: aPage, message: '{}' } });
await sleep(30);
const leaked = pipe.sent.slice(before);
console.log(JSON.stringify({ gotB, leaked }));
""")
    errs = {m["id"]: m for m in r["gotB"] if m.get("id") in (1, 2, 3, 4)}
    assert set(errs) == {1, 2, 3, 4}
    assert all("error" in m and "result" not in m for m in errs.values())
    assert r["leaked"] == [], "B's foreign-session commands reached Chrome"


def test_disconnect_detaches_the_clients_sessions():
    r = _run(r"""
const pipe = new FakePipe();
const mux = new G.Multiplexer(pipe);
const got = [];
const A = mux.createClient((m) => got.push(m));
await A.ready;
A.send({ id: 1, method: 'Target.attachToTarget', params: { targetId: 'T1', flatten: true } });
await sleep(30);
const page = got.find((m) => m.id === 1).result.sessionId;
const browser = A.browserSession;
A.close();
await sleep(30);
const detached = pipe.sent.filter((m) => m.method === 'Target.detachFromTarget')
  .map((m) => m.params.sessionId);
// A late event on a dropped session is not delivered to anyone.
const n = got.length;
pipe.emit('message', { method: 'Page.loadEventFired', sessionId: page, params: {} });
await sleep(10);
console.log(JSON.stringify({ detached, page, browser, late: got.length - n,
  known: mux.sessions.size }));
""")
    assert r["detached"] == [r["page"], r["browser"]]
    assert r["late"] == 0
    assert r["known"] == 0


def test_end_to_end_ws_client_through_gate():
    """A real RFC6455 client (node's own WebSocket where present, else a tiny
    hand client) talks CDP through the gate with the token."""
    r = _run(GATE_SETUP + r"""
// Minimal masked-frame client.
function frame(text) {
  const p = Buffer.from(text); const mask = crypto.randomBytes(4);
  let h;
  if (p.length < 126) { h = Buffer.from([0x81, 0x80 | p.length]); }
  else { h = Buffer.alloc(4); h[0] = 0x81; h[1] = 0x80 | 126; h.writeUInt16BE(p.length, 2); }
  const m = Buffer.from(p); for (let i = 0; i < m.length; i++) m[i] ^= mask[i % 4];
  return Buffer.concat([h, mask, m]);
}
const s = net.connect(port, '127.0.0.1');
let buf = Buffer.alloc(0); const msgs = []; let upgraded = false;
s.on('data', (d) => {
  buf = Buffer.concat([buf, d]);
  if (!upgraded) {
    const i = buf.indexOf('\r\n\r\n'); if (i < 0) return;
    upgraded = buf.slice(0, i).toString().startsWith('HTTP/1.1 101'); buf = buf.slice(i + 4);
  }
  while (buf.length >= 2) {
    let len = buf[1] & 0x7f, off = 2;
    if (len === 126) { len = buf.readUInt16BE(2); off = 4; }
    if (buf.length < off + len) break;
    msgs.push(JSON.parse(buf.slice(off, off + len).toString())); buf = buf.slice(off + len);
  }
});
await new Promise((r) => s.on('connect', r));
s.write(`GET ${gate.browserPath} HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n` +
  `Sec-WebSocket-Key: ${crypto.randomBytes(16).toString('base64')}\r\nSec-WebSocket-Version: 13\r\n` +
  `Authorization: Bearer ${token}\r\n\r\n`);
await sleep(50);
s.write(frame(JSON.stringify({ id: 42, method: 'Browser.getVersion' })));
await sleep(80);
s.destroy();
await sleep(50);
const detaches = pipe.sent.filter((m) => m.method === 'Target.detachFromTarget').length;
await gate.close();
console.log(JSON.stringify({ upgraded, msgs, detaches }));
""")
    assert r["upgraded"] is True
    assert r["msgs"] and r["msgs"][0]["id"] == 42 and r["msgs"][0]["result"]["product"] == "Fake/1"
    assert r["detaches"] == 1
