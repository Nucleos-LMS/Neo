"""Unit tests for the desktop CDP relay: frames, the per-device
relay engine, the registry, presence cleanup, the heartbeat's relay mode,
the WS auth refusal, and the app-side JS client + transport flag (via node).

The real-browser end to end lives in test_desktop_cdp_relay_e2e.py.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from neo.web import cdp_relay
from neo.web.tests.test_device_identity import ALEX, _login, app, client, env  # noqa: F401
from neo.web.tests.test_device_update_prompt import _pair

REPO = Path(__file__).resolve().parents[3]
DESKTOP = REPO / "desktop"


# --- frames -------------------------------------------------------------------

def test_frame_roundtrip():
    b = cdp_relay.encode(cdp_relay.T_DATA, 0xDEADBEEF, b"hello")
    assert b[0] == 2 and len(b) == 10
    assert cdp_relay.decode(b) == (2, 0xDEADBEEF, b"hello")
    assert cdp_relay.decode(cdp_relay.encode(cdp_relay.T_PING, 0)) == (4, 0, b"")
    assert cdp_relay.decode(b"\x01\x00") is None
    assert cdp_relay.decode("not bytes") is None


# --- the engine, with a fake app on the other end ------------------------------

class FakeApp:
    """Plays the desktop app: answers OPEN by echoing every DATA back."""

    def __init__(self):
        self.relay: cdp_relay.DeviceRelay | None = None
        self.frames: list[tuple[int, int, bytes]] = []
        self.ws_closed = False

    async def send(self, b: bytes):
        f = cdp_relay.decode(b)
        self.frames.append(f)
        ftype, sid, payload = f
        if ftype == cdp_relay.T_DATA:
            asyncio.get_running_loop().create_task(
                self.relay.on_message(cdp_relay.encode(cdp_relay.T_DATA, sid, b"echo:" + payload)))

    async def close_ws(self):
        self.ws_closed = True


def _run(coro):
    return asyncio.run(coro)


def test_relay_pipes_streams_and_registers():
    async def go():
        fake = FakeApp()
        r = cdp_relay.DeviceRelay("dev-u1", "a@x", fake.send, fake.close_ws, cdp_token="t")
        fake.relay = r
        await r.start()
        assert cdp_relay._register(r) is None
        try:
            url = cdp_relay.url_for("dev-u1")
            assert url == f"http://127.0.0.1:{r.port}"
            # Two concurrent client connections = two streams.
            r1, w1 = await asyncio.open_connection("127.0.0.1", r.port)
            r2, w2 = await asyncio.open_connection("127.0.0.1", r.port)
            w1.write(b"one")
            w2.write(b"two")
            await w1.drain()
            await w2.drain()
            got1 = await asyncio.wait_for(r1.read(100), 5)
            got2 = await asyncio.wait_for(r2.read(100), 5)
            assert got1 == b"echo:one" and got2 == b"echo:two"
            opens = [f for f in fake.frames if f[0] == cdp_relay.T_OPEN]
            assert len({sid for _, sid, _ in opens}) == 2
            # App-side CLOSE ends the local connection.
            sid1 = opens[0][1]
            await r.on_message(cdp_relay.encode(cdp_relay.T_CLOSE, sid1))
            assert await asyncio.wait_for(r1.read(100), 5) == b""
            # Client-side close sends CLOSE to the app.
            w2.close()
            for _ in range(100):
                if any(f[0] == cdp_relay.T_CLOSE for f in fake.frames):
                    break
                await asyncio.sleep(0.02)
            assert any(f[0] == cdp_relay.T_CLOSE for f in fake.frames)
            # PING -> PONG
            await r.on_message(cdp_relay.encode(cdp_relay.T_PING, 0))
            for _ in range(50):
                if any(f[0] == cdp_relay.T_PONG for f in fake.frames):
                    break
                await asyncio.sleep(0.02)
            assert any(f[0] == cdp_relay.T_PONG for f in fake.frames)
        finally:
            await r.close("test")
        assert fake.ws_closed
        assert cdp_relay.url_for("dev-u1") is None and r.url is None
        # The listener is gone.
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", r.port)

    _run(go())


def test_newer_relay_replaces_older_and_idle_is_dead():
    async def go():
        fa, fb = FakeApp(), FakeApp()
        a = cdp_relay.DeviceRelay("dev-u2", "a@x", fa.send, fa.close_ws)
        b = cdp_relay.DeviceRelay("dev-u2", "a@x", fb.send, fb.close_ws)
        await a.start()
        await b.start()
        try:
            assert cdp_relay._register(a) is None
            assert cdp_relay._register(b) is a
            await a.close("replaced")
            # Closing the replaced one must not unregister the newer one.
            assert cdp_relay.url_for("dev-u2") == b.url
            b.last_rx -= cdp_relay.IDLE_DEAD_SECS + 1
            assert cdp_relay.url_for("dev-u2") is None
            assert cdp_relay.snapshot()[0]["device_id"] == "dev-u2"
            assert "cdp_token" not in cdp_relay.snapshot()[0]
        finally:
            await b.close("test")
        assert cdp_relay.snapshot() == []

    _run(go())


def test_is_relay_url():
    assert cdp_relay.is_relay_url("http://127.0.0.1:4567")
    assert cdp_relay.is_relay_url("http://localhost:1")
    assert not cdp_relay.is_relay_url("https://x.trycloudflare.com")
    assert not cdp_relay.is_relay_url(None)


# --- server routes ---------------------------------------------------------------

def test_relay_ws_refuses_bad_secret(client, app, env):  # noqa: F811
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect) as ei:
        with client.websocket_connect("/ws/desktop/cdp-relay",
                                      headers={"Authorization": "Bearer nope"}):
            pass
    assert ei.value.code == 4401
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/desktop/cdp-relay"):
            pass


def test_relay_ws_accepts_paired_device_then_beat_publishes_and_drop_clears(client, app, env):  # noqa: F811
    _login(client, app, ALEX, role="super_admin")
    token = _pair(client)
    with client.websocket_connect("/ws/desktop/cdp-relay",
                                  headers={"Authorization": "Bearer " + token,
                                           "X-Neo-Cdp-Token": "gate-tok"}) as ws:
        ws.send_bytes(cdp_relay.encode(cdp_relay.T_PING, 0))
        assert cdp_relay.decode(ws.receive_bytes())[0] == cdp_relay.T_PONG
        snap = cdp_relay.snapshot()
        assert len(snap) == 1
        dev_id = snap[0]["device_id"]
        r = client.post("/api/desktop/register",
                        json={"secret": token, "cdp_relay": True, "cdp_token": "gate-tok",
                              "label": "Air"})
        assert r.status_code == 200, r.text
        assert r.json()["cdp_relay"] == {"supported": True, "active": True}
        from neo.core import devices
        stored = devices.cdp_url_for(dev_id) if hasattr(devices, "cdp_url_for") else None
        url = cdp_relay.url_for(dev_id)
        assert url and url.startswith("http://127.0.0.1:")
        if stored is not None:
            assert stored == url
        assert devices.cdp_headers(url, dev_id) == {"Authorization": "Bearer gate-tok"}
    # Socket gone -> relay closed -> endpoint no longer advertised.
    for _ in range(100):
        if not cdp_relay.snapshot():
            break
        import time
        time.sleep(0.02)
    assert cdp_relay.url_for(dev_id) is None
    from neo.core import devices
    import time
    for _ in range(100):
        if not devices.cdp_headers(url, dev_id):
            break
        time.sleep(0.02)
    assert not devices.cdp_headers(url, dev_id)


def test_beat_in_relay_mode_without_a_relay_is_presence_only(client, app, env):  # noqa: F811
    _login(client, app, ALEX, role="super_admin")
    token = _pair(client)
    r = client.post("/api/desktop/register",
                    json={"secret": token, "cdp_relay": True, "cdp_token": "x", "label": "Air"})
    assert r.status_code == 200, r.text
    assert r.json()["cdp_relay"] == {"supported": True, "active": False}


# --- devices.drop_cdp_url --------------------------------------------------------

def test_drop_cdp_url_only_clears_a_matching_endpoint(monkeypatch):
    from neo.core import devices
    data = {"cdp_url": "http://127.0.0.1:9", "cdp_token": "t",
            "devices": {"d1": {"cdp_url": "http://127.0.0.1:9", "cdp_token": "t"},
                        "d2": {"cdp_url": "https://other", "cdp_token": "u"}}}
    written = []
    monkeypatch.setattr(devices, "_load_bridge", lambda: data)
    monkeypatch.setattr(devices, "_write_bridge", lambda d: written.append(json.loads(json.dumps(d))))
    assert devices.drop_cdp_url("d2", "http://127.0.0.1:9") is False or \
        data["devices"]["d2"]["cdp_url"] == "https://other"
    written.clear()
    assert devices.drop_cdp_url("d1", "http://127.0.0.1:9/") is True
    assert data["devices"]["d1"]["cdp_url"] is None and "cdp_token" not in data["devices"]["d1"]
    assert data["cdp_url"] is None
    assert data["devices"]["d2"]["cdp_url"] == "https://other"
    assert written
    assert devices.drop_cdp_url("d1", "http://127.0.0.1:9") is False
    assert devices.drop_cdp_url("", "x") is False


# --- the app side (node) -------------------------------------------------------

NODE_JS = r"""
const assert = require('assert');
const net = require('net');
const http = require('http');
const crypto = require('crypto');
const R = require(process.env.DESKTOP + '/cdp_relay.js');
const { cdpTransport } = require(process.env.DESKTOP + '/bridge.js');

// frames
const f = R.encodeFrame(R.T_DATA, 7, Buffer.from('abc'));
assert.deepStrictEqual(R.decodeFrame(f), { type: 2, streamId: 7, payload: Buffer.from('abc') });
assert.strictEqual(R.relayUrl('https://neo.example.com'), 'wss://neo.example.com/ws/desktop/cdp-relay');
assert.strictEqual(R.relayUrl('http://127.0.0.1:8443'), 'ws://127.0.0.1:8443/ws/desktop/cdp-relay');

// transport flag
delete process.env.NEO_CDP_TRANSPORT;
assert.strictEqual(cdpTransport({}), 'relay');
assert.strictEqual(cdpTransport({ cdpTransport: 'tunnel' }), 'tunnel');
assert.strictEqual(cdpTransport({ cdpTransport: 'bogus' }), 'relay');
process.env.NEO_CDP_TRANSPORT = 'tunnel';
assert.strictEqual(cdpTransport({ cdpTransport: 'relay' }), 'tunnel');
delete process.env.NEO_CDP_TRANSPORT;

// RelayClient against a tiny in-test WS server + a local "gate" echo server.
function wsFrame(op, payload) {
  const len = payload.length;
  let hdr;
  if (len < 126) { hdr = Buffer.from([0x80 | op, len]); }
  else { hdr = Buffer.alloc(4); hdr[0] = 0x80 | op; hdr[1] = 126; hdr.writeUInt16BE(len, 2); }
  return Buffer.concat([hdr, payload]);
}
function parse(buf) { // client frames are masked
  const out = [];
  while (buf.length >= 2) {
    let len = buf[1] & 0x7f; let off = 2;
    if (len === 126) { len = buf.readUInt16BE(2); off = 4; }
    const mask = buf.slice(off, off + 4); off += 4;
    if (buf.length < off + len) break;
    const p = Buffer.from(buf.slice(off, off + len));
    for (let i = 0; i < p.length; i++) p[i] ^= mask[i % 4];
    out.push({ op: buf[0] & 0x0f, p });
    buf = buf.slice(off + len);
  }
  return [out, buf];
}

const gate = net.createServer((s) => s.on('data', (d) => s.write(Buffer.concat([Buffer.from('gate:'), d]))));
gate.listen(0, '127.0.0.1', () => {
  let headers = null;
  const srv = http.createServer((req, res) => { res.writeHead(404); res.end(); });
  srv.on('upgrade', (req, sock) => {
    if (req.url !== R.RELAY_PATH) { sock.end('HTTP/1.1 404 Not Found\r\n\r\n'); return; }
    headers = req.headers;
    const acc = crypto.createHash('sha1').update(req.headers['sec-websocket-key'] +
      R.WS_GUID).digest('base64');
    sock.write('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n' +
      'Sec-WebSocket-Accept: ' + acc + '\r\n\r\n');
    let buf = Buffer.alloc(0);
    sock.on('data', (d) => {
      buf = Buffer.concat([buf, d]);
      let msgs; [msgs, buf] = parse(buf);
      for (const m of msgs) {
        if (m.op !== 2) continue;
        const fr = R.decodeFrame(m.p);
        if (fr.type === R.T_DATA) {
          assert.strictEqual(fr.streamId, 5);
          assert.strictEqual(fr.payload.toString(), 'gate:hi');
          sock.write(wsFrame(2, R.encodeFrame(R.T_CLOSE, 5)));
          setTimeout(() => { rc.close(); srv.close(); gate.close();
            process.stdout.write('OK\n'); }, 50);
        }
      }
    });
    sock.write(wsFrame(2, R.encodeFrame(R.T_OPEN, 5)));
    sock.write(wsFrame(2, R.encodeFrame(R.T_DATA, 5, Buffer.from('hi'))));
  });
  let rc;
  srv.listen(0, '127.0.0.1', async () => {
    const base = 'http://127.0.0.1:' + srv.address().port;
    rc = new R.RelayClient({ url: R.relayUrl(base), deviceSecret: 'sek', cdpToken: 'ctk',
      gatePort: gate.address().port });
    await rc.connect();
    assert.ok(rc.alive());
    assert.strictEqual(headers['authorization'], 'Bearer sek');
    assert.strictEqual(headers['x-neo-cdp-token'], 'ctk');
    // A 404 upgrade surfaces as err.status (the bridge's fallback signal).
    try {
      await R.wsConnect('ws://127.0.0.1:' + srv.address().port + '/nope', {}, 3000);
      assert.fail('expected 404');
    } catch (e) { assert.strictEqual(e.status, 404); }
  });
});
setTimeout(() => { process.stdout.write('TIMEOUT\n'); process.exit(1); }, 8000).unref();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_js_relay_client_and_transport_flag(tmp_path):
    p = subprocess.run(["node", "-e", NODE_JS], env={"DESKTOP": str(DESKTOP),
                                                    "PATH": f"{Path(shutil.which('node')).parent}:/usr/bin:/bin",
                                                    "HOME": str(tmp_path)},
                       capture_output=True, text=True, timeout=30)
    assert p.returncode == 0 and "OK" in p.stdout, p.stdout + p.stderr
