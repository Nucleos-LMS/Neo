'use strict';
// Neo Desktop — CDP RELAY (reverse WebSocket to Neo's own server)
//
// WHY: the bridge used to publish its CDP gate through
// an account-less trycloudflare quick tunnel. Quick tunnels are rate-limited
// per public IP (two devices behind one IP trip 429 on each
// other), every restart minted a new random hostname, and a third party
// sat in the path of every byte Neo sent to the browser. The app already has
// an authenticated outbound connection to Neo (the heartbeat); this carries
// CDP over a second one of those instead.
//
// Shape:
//
//   Neo server                                   this app
//   ----------                                   --------
//   Playwright -> 127.0.0.1:<relay port>  ==WS==>  RelayClient -> 127.0.0.1:<gate port>
//                 (one per device, opened           (one TCP socket per stream)
//                  when this WS connects)
//
// The relay is a byte pipe, nothing more. Every request still reaches the
// gate in cdp_gate.js and still has to present the gate's bearer token: the
// relay adds a transport, never a way around the gate. The server side opens a
// loopback listener per connected device and forwards each TCP connection it
// accepts there as a "stream" over this WebSocket.
//
// Wire format: binary WebSocket messages, each one frame:
//   byte 0      type   1 OPEN (server->app), 2 DATA (both), 3 CLOSE (both),
//                      4 PING (either), 5 PONG (either)
//   bytes 1..4  stream id, uint32 BE (0 for PING/PONG)
//   bytes 5..   payload (DATA only)
//
// Auth on the upgrade: `Authorization: Bearer <device secret>` (the same
// paired-device token the heartbeat proves itself with) and
// `X-Neo-Cdp-Token: <gate token>` so the server binds the token to the relay
// URL it advertises for this device.
//
// Zero npm dependencies, like cdp_gate.js: Electron 31's Node has no global
// WebSocket, and the client side of RFC 6455 we need is small.

const { EventEmitter } = require('events');
const crypto = require('crypto');
const http = require('http');
const https = require('https');
const net = require('net');

const T_OPEN = 1;
const T_DATA = 2;
const T_CLOSE = 3;
const T_PING = 4;
const T_PONG = 5;

const WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11';
const MAX_WS_MESSAGE = 64 * 1024 * 1024;
const RELAY_PATH = '/ws/desktop/cdp-relay';

function encodeFrame(type, streamId, payload) {
  const len = payload ? payload.length : 0;
  const b = Buffer.allocUnsafe(5 + len);
  b[0] = type;
  b.writeUInt32BE(streamId >>> 0, 1);
  if (len) payload.copy(b, 5);
  return b;
}

function decodeFrame(buf) {
  if (!buf || buf.length < 5) return null;
  return { type: buf[0], streamId: buf.readUInt32BE(1), payload: buf.subarray(5) };
}

/** The relay's ws(s):// URL for a server base (https://host -> wss://host/ws/...). */
function relayUrl(serverBase) {
  const u = new URL(String(serverBase || '').replace(/\/+$/, '') + RELAY_PATH);
  u.protocol = u.protocol === 'http:' ? 'ws:' : 'wss:';
  return u.toString();
}

// ---------------------------------------------------------------------------
// Minimal RFC 6455 CLIENT connection over an already-upgraded socket. Frames
// we send are masked (clients MUST mask); frames we receive must not be.

class WsClientConn extends EventEmitter {
  constructor(socket, head) {
    super();
    this.socket = socket;
    this.closed = false;
    this._buf = head && head.length ? Buffer.from(head) : Buffer.alloc(0);
    this._frag = null;
    socket.setNoDelay(true);
    socket.on('data', (d) => {
      this._buf = this._buf.length ? Buffer.concat([this._buf, d]) : d;
      this._parse();
    });
    socket.on('drain', () => this.emit('drain'));
    const gone = () => this._gone();
    socket.on('close', gone);
    socket.on('end', gone);
    socket.on('error', gone);
    if (this._buf.length) setImmediate(() => this._parse());
  }

  _parse() {
    while (!this.closed) {
      const b = this._buf;
      if (b.length < 2) return;
      const fin = (b[0] & 0x80) !== 0;
      const opcode = b[0] & 0x0f;
      const masked = (b[1] & 0x80) !== 0;
      let len = b[1] & 0x7f;
      let off = 2;
      if (len === 126) {
        if (b.length < 4) return;
        len = b.readUInt16BE(2);
        off = 4;
      } else if (len === 127) {
        if (b.length < 10) return;
        const big = b.readBigUInt64BE(2);
        if (big > BigInt(MAX_WS_MESSAGE)) return this.close(1009);
        len = Number(big);
        off = 10;
      }
      let mask = null;
      if (masked) {
        if (b.length < off + 4) return;
        mask = b.subarray(off, off + 4);
        off += 4;
      }
      if (b.length < off + len) return;
      let payload = b.subarray(off, off + len);
      if (mask) {
        const p = Buffer.allocUnsafe(len);
        for (let i = 0; i < len; i++) p[i] = payload[i] ^ mask[i & 3];
        payload = p;
      } else {
        payload = Buffer.from(payload);
      }
      this._buf = b.subarray(off + len);
      if (opcode >= 0x8) {
        if (opcode === 0x8) return this.close(1000);
        if (opcode === 0x9) this._send(0xa, payload);
        continue;
      }
      if (opcode === 0x0) {
        if (!this._frag) return this.close(1002);
      } else if (opcode === 0x1 || opcode === 0x2) {
        if (this._frag) return this.close(1002);
        this._frag = { parts: [], size: 0, opcode };
      } else {
        return this.close(1002);
      }
      this._frag.parts.push(payload);
      this._frag.size += len;
      if (this._frag.size > MAX_WS_MESSAGE) return this.close(1009);
      if (fin) {
        const whole = this._frag.parts.length === 1
          ? this._frag.parts[0] : Buffer.concat(this._frag.parts);
        this._frag = null;
        this.emit('message', whole);
      }
    }
  }

  /** Returns false when the socket's buffer is full (wait for 'drain'). */
  _send(opcode, payload) {
    if (this.closed) return false;
    const len = payload.length;
    let header;
    if (len < 126) {
      header = Buffer.alloc(2);
      header[1] = 0x80 | len;
    } else if (len < 65536) {
      header = Buffer.alloc(4);
      header[1] = 0x80 | 126;
      header.writeUInt16BE(len, 2);
    } else {
      header = Buffer.alloc(10);
      header[1] = 0x80 | 127;
      header.writeBigUInt64BE(BigInt(len), 2);
    }
    header[0] = 0x80 | opcode;
    const mask = crypto.randomBytes(4);
    const body = Buffer.allocUnsafe(len);
    for (let i = 0; i < len; i++) body[i] = payload[i] ^ mask[i & 3];
    try {
      return this.socket.write(Buffer.concat([header, mask, body]));
    } catch (_e) {
      this._gone();
      return false;
    }
  }

  sendBinary(buf) {
    return this._send(0x2, buf);
  }

  close(code) {
    if (this.closed) return;
    const p = Buffer.alloc(2);
    p.writeUInt16BE(code || 1000, 0);
    this._send(0x8, p);
    this._gone();
    try { this.socket.end(); } catch (_e) { /* ignore */ }
    setTimeout(() => { try { this.socket.destroy(); } catch (_e) { /* ignore */ } }, 1000).unref();
  }

  _gone() {
    if (this.closed) return;
    this.closed = true;
    this.emit('close');
  }
}

/** Open a client WebSocket. Resolves a WsClientConn; rejects with an Error
 *  whose .status is the HTTP status when the server refused the upgrade
 *  (401 = bad device secret, 404 = a server without the relay). */
function wsConnect(url, headers, timeoutMs) {
  return new Promise((resolve, reject) => {
    const u = new URL(url);
    const secure = u.protocol === 'wss:';
    const mod = secure ? https : http;
    const key = crypto.randomBytes(16).toString('base64');
    const req = mod.request({
      host: u.hostname,
      port: u.port || (secure ? 443 : 80),
      path: u.pathname + u.search,
      method: 'GET',
      servername: secure ? u.hostname : undefined,
      headers: Object.assign({
        'Connection': 'Upgrade',
        'Upgrade': 'websocket',
        'Sec-WebSocket-Version': '13',
        'Sec-WebSocket-Key': key
      }, headers || {})
    });
    let done = false;
    const timer = setTimeout(() => {
      if (done) return;
      done = true;
      try { req.destroy(); } catch (_e) { /* ignore */ }
      reject(new Error('relay connect timed out'));
    }, timeoutMs || 15000);
    req.on('upgrade', (res, socket, head) => {
      if (done) { try { socket.destroy(); } catch (_e) { /* ignore */ } return; }
      done = true;
      clearTimeout(timer);
      const want = crypto.createHash('sha1').update(key + WS_GUID).digest('base64');
      if (res.headers['sec-websocket-accept'] !== want) {
        try { socket.destroy(); } catch (_e) { /* ignore */ }
        return reject(new Error('relay handshake: bad Sec-WebSocket-Accept'));
      }
      resolve(new WsClientConn(socket, head));
    });
    req.on('response', (res) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      res.resume();
      const e = new Error(`relay refused the connection (HTTP ${res.statusCode})`);
      e.status = res.statusCode;
      reject(e);
    });
    req.on('error', (err) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      reject(err);
    });
    req.end();
  });
}

// ---------------------------------------------------------------------------
// The relay client: one WebSocket to Neo, many streams to the local gate.

class RelayClient extends EventEmitter {
  /** opts: { url, deviceSecret, cdpToken, gatePort, pingMs=20000,
   *          deadMs=60000, connectTimeoutMs=15000 } */
  constructor(opts) {
    super();
    this.url = opts.url;
    this._secret = opts.deviceSecret;
    this._cdpToken = opts.cdpToken;
    this.gatePort = opts.gatePort;
    this.pingMs = opts.pingMs || 20000;
    this.deadMs = opts.deadMs || 60000;
    this.connectTimeoutMs = opts.connectTimeoutMs || 15000;
    this.conn = null;
    this.streams = new Map(); // id -> net.Socket
    this.connected = false;
    this.connectedAt = 0;
    this.lastPongAt = 0;
    this._pingTimer = null;
    this._paused = false;
  }

  async connect() {
    const conn = await wsConnect(this.url, {
      'Authorization': 'Bearer ' + this._secret,
      'X-Neo-Cdp-Token': this._cdpToken || ''
    }, this.connectTimeoutMs);
    this.conn = conn;
    this.connected = true;
    this.connectedAt = Date.now();
    this.lastPongAt = Date.now();
    conn.on('message', (m) => this._onMessage(m));
    conn.on('drain', () => this._resumeAll());
    conn.on('close', () => this._onClose());
    this._pingTimer = setInterval(() => this._tick(), this.pingMs);
    if (this._pingTimer.unref) this._pingTimer.unref();
    return this;
  }

  /** Healthy = open and the server answered a ping recently. */
  alive() {
    return this.connected && !!this.conn && !this.conn.closed &&
      Date.now() - this.lastPongAt < this.deadMs;
  }

  _tick() {
    if (!this.connected) return;
    if (Date.now() - this.lastPongAt >= this.deadMs) {
      this.emit('log', 'Relay: no answer from Neo in ' +
        Math.round(this.deadMs / 1000) + 's; dropping the connection.');
      this.close();
      return;
    }
    this._sendFrame(T_PING, 0);
  }

  _sendFrame(type, id, payload) {
    if (!this.conn || this.conn.closed) return false;
    return this.conn.sendBinary(encodeFrame(type, id, payload));
  }

  _onMessage(buf) {
    const f = decodeFrame(buf);
    if (!f) return;
    switch (f.type) {
      case T_OPEN: return this._openStream(f.streamId);
      case T_DATA: {
        const s = this.streams.get(f.streamId);
        if (s && !s.destroyed) s.write(f.payload);
        return;
      }
      case T_CLOSE: {
        const s = this.streams.get(f.streamId);
        if (s) {
          this.streams.delete(f.streamId);
          try { s.end(); } catch (_e) { /* ignore */ }
          setTimeout(() => { try { s.destroy(); } catch (_e) { /* ignore */ } }, 2000).unref();
        }
        return;
      }
      case T_PING: this._sendFrame(T_PONG, 0); return;
      case T_PONG: this.lastPongAt = Date.now(); return;
      default: return;
    }
  }

  _openStream(id) {
    if (this.streams.has(id)) return;
    // ONLY ever the local gate: the relay cannot be pointed anywhere else.
    const s = net.connect({ host: '127.0.0.1', port: this.gatePort });
    s.setNoDelay(true);
    this.streams.set(id, s);
    s.on('data', (d) => {
      if (!this._sendFrame(T_DATA, id, d)) {
        // The WebSocket's buffer is full: stop reading the gate until it drains.
        this._paused = true;
        s.pause();
      }
    });
    const gone = () => {
      if (this.streams.get(id) !== s) return;
      this.streams.delete(id);
      this._sendFrame(T_CLOSE, id);
    };
    s.on('end', gone);
    s.on('close', gone);
    s.on('error', gone);
  }

  _resumeAll() {
    if (!this._paused) return;
    this._paused = false;
    for (const s of this.streams.values()) {
      try { s.resume(); } catch (_e) { /* ignore */ }
    }
  }

  _onClose() {
    if (!this.connected) return;
    this.connected = false;
    if (this._pingTimer) clearInterval(this._pingTimer);
    this._pingTimer = null;
    for (const s of this.streams.values()) {
      try { s.destroy(); } catch (_e) { /* ignore */ }
    }
    this.streams.clear();
    this.emit('close');
  }

  close() {
    if (this.conn) this.conn.close(1000);
    this._onClose();
  }
}

module.exports = {
  RelayClient,
  WsClientConn,
  wsConnect,
  relayUrl,
  encodeFrame,
  decodeFrame,
  RELAY_PATH,
  WS_GUID,
  T_OPEN, T_DATA, T_CLOSE, T_PING, T_PONG
};
