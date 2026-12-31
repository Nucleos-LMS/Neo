'use strict';
// Neo Desktop — CDP GATE
//
// The bridge Chrome has NO TCP debugging port. It is launched with
// --remote-debugging-pipe, so the only way to drive it is through the two
// file descriptors its parent (this app) holds. This module is the one door
// to that pipe:
//
//   PipeTransport  NUL-delimited JSON over Chrome's fds 3 (in) / 4 (out).
//   Multiplexer    many CDP clients on the single pipe. Each client gets its
//                  own browser session (Target.attachToBrowserTarget); ids are
//                  rewritten to a global counter and mapped back; every
//                  session belongs to exactly one client, and a client that
//                  names a session it does not own is refused.
//   CdpGate        an HTTP + WebSocket server on 127.0.0.1, ephemeral port.
//                  Every request and every upgrade must carry
//                  `Authorization: Bearer <token>` (constant-time compare);
//                  anything else gets 401 and a closed socket, never a CDP
//                  byte. The token is minted per bridge start and lives in
//                  memory only.
//
// Why: the old bridge ran Chrome on a fixed loopback port 9222
// and adopted whatever answered there. Loopback is shared by every OS user on
// a machine, so on a two-user Mac one person's Neo app drove the other
// person's bridge Chrome, signed into the other person's accounts. Chrome's
// own CDP port has no authentication at all, and the public tunnel pointed
// straight at it. Now the tunnel points here, and here checks the token.
//
// Zero npm dependencies on purpose: the app ships with none, and the
// WebSocket server side of RFC 6455 that CDP needs is small.

const { EventEmitter } = require('events');
const crypto = require('crypto');
const http = require('http');

const WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11';
const MAX_WS_MESSAGE = 256 * 1024 * 1024;
// Per-client outbound backpressure. Chrome's pipe cannot be paused
// per client, so when a client reads slower than Chrome emits (the relay's
// uplink to Neo is the usual cause), the bytes pile up in this process's
// socket write queue without limit: we measured Neo's own RSS going
// 227 MB -> 1.5 GB in 7 minutes on a Mac streaming ~2 MB/s of CDP events.
//   above SOFT: drop chatty EVENTS (never a response, never a lifecycle event);
//   above HARD: disconnect the client (its sessions are detached, Chrome
//   stops sending to it, and it reconnects clean).
const OUT_SOFT = Number(process.env.NEO_CDP_OUT_SOFT) || 4 * 1024 * 1024;
const OUT_HARD = Number(process.env.NEO_CDP_OUT_HARD) || 48 * 1024 * 1024;
// Session ids for the 'session' event, unique across gates in this process
// (a bridge restart opens a new gate; its ids must not collide).
let sessionSeq = 0;
const SHEDDABLE = /^(Network\.|Log\.entryAdded$|Debugger\.script(Parsed|FailedToParse)$|Page\.screencastFrame$|Runtime\.consoleAPICalled$)/;

function mintToken() {
  return crypto.randomBytes(32).toString('base64url');
}

function _digest(s) {
  return crypto.createHash('sha256').update(String(s), 'utf8').digest();
}

/** Constant-time check of an Authorization header against the token. Both
 *  sides are hashed first so the compare is over equal-length buffers and the
 *  token's length never leaks through timing either. */
function bearerMatches(header, tokenDigest) {
  const m = /^Bearer\s+(\S+)\s*$/i.exec(String(header || ''));
  if (!m || !tokenDigest) return false;
  return crypto.timingSafeEqual(_digest(m[1]), tokenDigest);
}

// ---------------------------------------------------------------------------
// Pipe transport

class PipeTransport extends EventEmitter {
  /** `toChrome` is Chrome's fd 3 (it reads), `fromChrome` its fd 4. */
  constructor(toChrome, fromChrome) {
    super();
    this._w = toChrome;
    this._chunks = [];
    this.closed = false;
    const done = () => this._close();
    fromChrome.on('data', (chunk) => this._onData(chunk));
    fromChrome.on('end', done);
    fromChrome.on('close', done);
    fromChrome.on('error', done);
    toChrome.on('error', done);
    toChrome.on('close', done);
  }

  _onData(chunk) {
    let start = 0;
    for (;;) {
      const nul = chunk.indexOf(0, start);
      if (nul === -1) break;
      this._chunks.push(chunk.subarray(start, nul));
      const text = Buffer.concat(this._chunks).toString('utf8');
      this._chunks = [];
      start = nul + 1;
      let msg;
      try {
        msg = JSON.parse(text);
      } catch (_e) {
        continue; // Chrome only writes JSON; a torn message is dropped
      }
      this.emit('message', msg);
    }
    if (start < chunk.length) this._chunks.push(chunk.subarray(start));
  }

  send(obj) {
    if (this.closed) return false;
    try {
      this._w.write(JSON.stringify(obj));
      this._w.write('\0');
      return true;
    } catch (_e) {
      this._close();
      return false;
    }
  }

  _close() {
    if (this.closed) return;
    this.closed = true;
    this.emit('close');
  }
}

// ---------------------------------------------------------------------------
// Multiplexer

class MuxClient extends EventEmitter {
  constructor(mux, deliver) {
    super();
    this.mux = mux;
    this._deliver = deliver;
    this.browserSession = null;
    this.closed = false;
    this._queue = [];
    this.ready = null;
  }

  /** A raw CDP message from this client (string or object). */
  send(raw) {
    if (this.closed) return;
    let msg = raw;
    if (typeof raw === 'string' || Buffer.isBuffer(raw)) {
      try {
        msg = JSON.parse(String(raw));
      } catch (_e) {
        this._deliver({ id: 0, error: { code: -32700, message: 'Parse error' } });
        return;
      }
    }
    if (!msg || typeof msg !== 'object' || typeof msg.id !== 'number' ||
        typeof msg.method !== 'string') {
      this._deliver({
        id: msg && typeof msg.id === 'number' ? msg.id : 0,
        error: { code: -32600, message: 'Invalid request' }
      });
      return;
    }
    if (!this.browserSession) {
      this._queue.push(msg);
      return;
    }
    this.mux._fromClient(this, msg);
  }

  _flush() {
    const q = this._queue;
    this._queue = [];
    for (const m of q) this.mux._fromClient(this, m);
  }

  close() {
    if (this.closed) return;
    this.closed = true;
    this.mux._dropClient(this);
    this.emit('close');
  }
}

class Multiplexer extends EventEmitter {
  constructor(transport) {
    super();
    this.t = transport;
    this.nextId = 1;
    this.pending = new Map(); // global id -> {client,id,sessionId} | {resolve,reject}
    this.sessions = new Map(); // sessionId -> MuxClient
    // Page reaper input: which page each session drives, and which
    // sessions have a screencast running (the pane streaming it to a human).
    this.sessionTarget = new Map(); // sessionId -> targetId
    this.casting = new Set(); // sessionId
    this.clients = new Set();
    this.closed = false;
    transport.on('message', (m) => this._fromBrowser(m));
    transport.on('close', () => this._onClose());
  }

  /** An internal command on the pipe's root (browser) session. */
  call(method, params, timeoutMs) {
    if (this.closed) return Promise.reject(new Error('browser pipe closed'));
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      let timer = null;
      if (timeoutMs) {
        timer = setTimeout(() => {
          this.pending.delete(id);
          reject(new Error(`${method} timed out`));
        }, timeoutMs);
      }
      this.pending.set(id, {
        resolve: (v) => { if (timer) clearTimeout(timer); resolve(v); },
        reject: (e) => { if (timer) clearTimeout(timer); reject(e); }
      });
      this.t.send({ id, method, params: params || {} });
    });
  }

  /** A new external client. `deliver(obj)` receives every message meant for
   *  it, already de-multiplexed (its own ids, its own sessions only). */
  createClient(deliver) {
    const c = new MuxClient(this, deliver);
    this.clients.add(c);
    c.ready = this.call('Target.attachToBrowserTarget', {})
      .then((r) => {
        if (c.closed) {
          this.call('Target.detachFromTarget', { sessionId: r.sessionId }).catch(() => {});
          return;
        }
        c.browserSession = r.sessionId;
        this.sessions.set(r.sessionId, c);
        c._flush();
      })
      .catch((e) => {
        c.close();
        throw e;
      });
    c.ready.catch(() => {});
    return c;
  }

  /** Target ids whose screencast is running right now. */
  screencastTargets() {
    const out = new Set();
    for (const sid of this.casting) {
      const tid = this.sessionTarget.get(sid);
      if (tid) out.add(tid);
    }
    return out;
  }

  _forgetSession(sid) {
    this.sessionTarget.delete(sid);
    this.casting.delete(sid);
  }

  _owns(client, sessionId) {
    return this.sessions.get(sessionId) === client;
  }

  _fromClient(client, msg) {
    if (this.closed || client.closed) return;
    const named = msg.sessionId;
    if (named !== undefined && !this._owns(client, named)) {
      client._deliver({
        id: msg.id, sessionId: named,
        error: { code: -32001, message: 'Session with given id not found.' }
      });
      return;
    }
    // Target.detachFromTarget / sendMessageToTarget name a session in their
    // params: the same ownership rule applies there.
    const p = msg.params;
    if (p && typeof p === 'object' && typeof p.sessionId === 'string' &&
        !this._owns(client, p.sessionId)) {
      client._deliver(Object.assign(
        { id: msg.id },
        named !== undefined ? { sessionId: named } : {},
        { error: { code: -32602, message: 'No session with given id' } }
      ));
      return;
    }
    if (named !== undefined) {
      if (msg.method === 'Page.startScreencast') this.casting.add(named);
      else if (msg.method === 'Page.stopScreencast') this.casting.delete(named);
    }
    const gid = this.nextId++;
    this.pending.set(gid, {
      client, id: msg.id, sessionId: named,
      attachTarget: msg.method === 'Target.attachToTarget' && p && typeof p.targetId === 'string'
        ? p.targetId : undefined
    });
    const out = Object.assign({}, msg, {
      id: gid,
      sessionId: named !== undefined ? named : client.browserSession
    });
    this.t.send(out);
  }

  _fromBrowser(msg) {
    if (!msg || typeof msg !== 'object') return;
    if (typeof msg.id === 'number') {
      const p = this.pending.get(msg.id);
      if (!p) return;
      this.pending.delete(msg.id);
      if (p.resolve) {
        if (msg.error) p.reject(new Error(msg.error.message || 'CDP error'));
        else p.resolve(msg.result || {});
        return;
      }
      if (p.client.closed) return;
      // Sessions created by an explicit attach belong to whoever asked.
      if (msg.result && typeof msg.result.sessionId === 'string') {
        this.sessions.set(msg.result.sessionId, p.client);
        if (p.attachTarget) this.sessionTarget.set(msg.result.sessionId, p.attachTarget);
      }
      const out = Object.assign({}, msg, { id: p.id });
      if (p.sessionId === undefined) delete out.sessionId;
      else out.sessionId = p.sessionId;
      p.client._deliver(out);
      return;
    }
    const sid = msg.sessionId;
    if (!sid) {
      this.emit('rootEvent', msg);
      return;
    }
    const owner = this.sessions.get(sid);
    if (!owner || owner.closed) return;
    const params = msg.params || {};
    if (msg.method === 'Target.attachedToTarget' && typeof params.sessionId === 'string') {
      this.sessions.set(params.sessionId, owner);
      if (params.targetInfo && typeof params.targetInfo.targetId === 'string') {
        this.sessionTarget.set(params.sessionId, params.targetInfo.targetId);
      }
    } else if (msg.method === 'Target.detachedFromTarget' &&
               typeof params.sessionId === 'string' &&
               this.sessions.get(params.sessionId) === owner) {
      this.sessions.delete(params.sessionId);
      this._forgetSession(params.sessionId);
    }
    const out = Object.assign({}, msg);
    if (sid === owner.browserSession) delete out.sessionId;
    owner._deliver(out);
  }

  _dropClient(client) {
    this.clients.delete(client);
    const mine = [];
    for (const [sid, c] of this.sessions) if (c === client) mine.push(sid);
    for (const sid of mine) { this.sessions.delete(sid); this._forgetSession(sid); }
    for (const [gid, p] of this.pending) if (p.client === client) this.pending.delete(gid);
    if (this.closed) return;
    // Children first, then the browser session they hang off.
    for (const sid of mine) {
      if (sid === client.browserSession) continue;
      this.call('Target.detachFromTarget', { sessionId: sid }).catch(() => {});
    }
    if (client.browserSession) {
      this.call('Target.detachFromTarget', { sessionId: client.browserSession }).catch(() => {});
    }
  }

  _onClose() {
    if (this.closed) return;
    this.closed = true;
    for (const [, p] of this.pending) if (p.reject) p.reject(new Error('browser pipe closed'));
    this.pending.clear();
    for (const c of Array.from(this.clients)) c.close();
    this.emit('close');
  }

  close() {
    this._onClose();
  }
}

// ---------------------------------------------------------------------------
// Minimal RFC 6455 server-side connection

class WsConn extends EventEmitter {
  constructor(socket, head) {
    super();
    this.socket = socket;
    this.closed = false;
    this._buf = head && head.length ? Buffer.from(head) : Buffer.alloc(0);
    this._frag = null; // {opcode, parts: [], size}
    socket.setNoDelay(true);
    socket.on('data', (d) => {
      this._buf = this._buf.length ? Buffer.concat([this._buf, d]) : d;
      this._parse();
    });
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
      if (!masked) return this.close(1002); // clients MUST mask
      if (b.length < off + 4 + len) return;
      const mask = b.subarray(off, off + 4);
      const payload = Buffer.allocUnsafe(len);
      const src = off + 4;
      for (let i = 0; i < len; i++) payload[i] = b[src + i] ^ mask[i & 3];
      this._buf = b.subarray(src + len);
      if (opcode >= 0x8) {
        if (!fin || len > 125) return this.close(1002);
        if (opcode === 0x8) return this.close(1000);
        if (opcode === 0x9) this._send(0xa, payload);
        continue; // pong: nothing to do
      }
      if (opcode === 0x0) {
        if (!this._frag) return this.close(1002);
      } else if (opcode === 0x1 || opcode === 0x2) {
        if (this._frag) return this.close(1002);
        this._frag = { parts: [], size: 0 };
      } else {
        return this.close(1002);
      }
      this._frag.parts.push(payload);
      this._frag.size += len;
      if (this._frag.size > MAX_WS_MESSAGE) return this.close(1009);
      if (fin) {
        const whole = Buffer.concat(this._frag.parts);
        this._frag = null;
        this.emit('message', whole.toString('utf8'));
      }
    }
  }

  _send(opcode, payload) {
    if (this.closed) return;
    const len = payload.length;
    let header;
    if (len < 126) {
      header = Buffer.from([0x80 | opcode, len]);
    } else if (len < 65536) {
      header = Buffer.alloc(4);
      header[0] = 0x80 | opcode;
      header[1] = 126;
      header.writeUInt16BE(len, 2);
    } else {
      header = Buffer.alloc(10);
      header[0] = 0x80 | opcode;
      header[1] = 127;
      header.writeBigUInt64BE(BigInt(len), 2);
    }
    try {
      this.socket.write(Buffer.concat([header, payload]));
    } catch (_e) {
      this._gone();
    }
  }

  sendText(text) {
    this._send(0x1, Buffer.from(text, 'utf8'));
  }

  /** Bytes accepted by sendText but not yet taken by the peer. */
  queued() {
    return this.socket ? this.socket.writableLength : 0;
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

// ---------------------------------------------------------------------------
// The gate

function refuseUpgrade(socket, status, text) {
  try {
    socket.write(
      `HTTP/1.1 ${status} ${text}\r\nConnection: close\r\nContent-Length: 0\r\n\r\n`
    );
  } catch (_e) { /* ignore */ }
  try { socket.destroy(); } catch (_e) { /* ignore */ }
}

class CdpGate extends EventEmitter {
  /** opts: { mux, token, host='127.0.0.1' }. The token is not kept: only its
   *  digest, which is all the compare needs. */
  constructor(opts) {
    super();
    if (!opts || !opts.mux || !opts.token) throw new Error('CdpGate needs mux and token');
    this.mux = opts.mux;
    this._tokenDigest = _digest(opts.token);
    this.host = opts.host || '127.0.0.1';
    this.browserPath = `/devtools/browser/${crypto.randomUUID()}`;
    this.port = 0;
    this.conns = new Set();
    this._sockets = new Set();
    this.server = http.createServer((req, res) => this._onRequest(req, res));
    this.server.on('connection', (sock) => {
      this._sockets.add(sock);
      sock.on('close', () => this._sockets.delete(sock));
    });
    this.server.on('upgrade', (req, socket, head) => this._onUpgrade(req, socket, head));
    this.server.on('clientError', (_e, socket) => {
      try { socket.destroy(); } catch (_x) { /* ignore */ }
    });
  }

  listen(port) {
    return new Promise((resolve, reject) => {
      this.server.once('error', reject);
      this.server.listen(port || 0, this.host, () => {
        this.server.removeListener('error', reject);
        this.port = this.server.address().port;
        resolve(this.port);
      });
    });
  }

  close() {
    for (const c of Array.from(this.conns)) c.close(1001);
    this.conns.clear();
    return new Promise((resolve) => {
      let done = false;
      const finish = () => {
        if (done) return;
        done = true;
        resolve();
      };
      try {
        this.server.close(finish);
      } catch (_e) {
        return finish();
      }
      // Upgraded sockets are detached from the HTTP server's bookkeeping, so
      // its close callback can wait on them forever: end every socket we
      // ever accepted, and do not hang the caller on the callback.
      for (const sock of Array.from(this._sockets)) {
        try { sock.destroy(); } catch (_e) { /* ignore */ }
      }
      setTimeout(finish, 250);
    });
  }

  _authorized(req) {
    return bearerMatches(req.headers['authorization'], this._tokenDigest);
  }

  _wsUrl(req) {
    const fwdHost = String(req.headers['x-forwarded-host'] || '').split(',')[0].trim();
    const host = fwdHost || req.headers.host || `${this.host}:${this.port}`;
    const proto = String(req.headers['x-forwarded-proto'] || '').split(',')[0].trim();
    const scheme = proto === 'https' || proto === 'wss' ? 'wss' : 'ws';
    return `${scheme}://${host}${this.browserPath}`;
  }

  async _onRequest(req, res) {
    if (!this._authorized(req)) {
      res.writeHead(401, {
        'Content-Type': 'text/plain', 'Connection': 'close',
        'WWW-Authenticate': 'Bearer'
      });
      res.end('unauthorized\n');
      return;
    }
    const u = new URL(req.url, 'http://gate');
    const p = u.pathname.replace(/\/+$/, '') || '/';
    const json = (code, body) => {
      const s = JSON.stringify(body);
      res.writeHead(code, { 'Content-Type': 'application/json; charset=UTF-8',
        'Content-Length': Buffer.byteLength(s) });
      res.end(s);
    };
    try {
      if (p === '/json/version') {
        const v = await this.mux.call('Browser.getVersion', {}, 10000);
        return json(200, {
          'Browser': v.product,
          'Protocol-Version': v.protocolVersion,
          'User-Agent': v.userAgent,
          'V8-Version': v.jsVersion,
          'WebKit-Version': v.revision,
          'webSocketDebuggerUrl': this._wsUrl(req)
        });
      }
      if (p === '/json' || p === '/json/list') {
        const r = await this.mux.call('Target.getTargets', {}, 10000);
        return json(200, (r.targetInfos || []).map((t) => ({
          description: '', id: t.targetId, title: t.title, type: t.type, url: t.url
        })));
      }
      const close = /^\/json\/close\/([^/]+)$/.exec(p);
      if (close) {
        await this.mux.call('Target.closeTarget', { targetId: decodeURIComponent(close[1]) }, 10000);
        res.writeHead(200, { 'Content-Type': 'text/plain' });
        return res.end('Target is closing');
      }
      if (p === '/json/new' && req.method === 'PUT') {
        const url = u.search ? decodeURIComponent(u.search.slice(1)) : 'about:blank';
        const r = await this.mux.call('Target.createTarget', { url }, 10000);
        return json(200, { id: r.targetId, type: 'page', url });
      }
    } catch (e) {
      res.writeHead(500, { 'Content-Type': 'text/plain' });
      return res.end('browser unavailable\n');
    }
    res.writeHead(404, { 'Content-Type': 'text/plain' });
    res.end('not found\n');
  }

  _onUpgrade(req, socket, head) {
    if (!this._authorized(req)) return refuseUpgrade(socket, 401, 'Unauthorized');
    const path = new URL(req.url, 'http://gate').pathname;
    if (path !== this.browserPath) return refuseUpgrade(socket, 404, 'Not Found');
    const key = req.headers['sec-websocket-key'];
    if (String(req.headers.upgrade || '').toLowerCase() !== 'websocket' || !key ||
        String(req.headers['sec-websocket-version'] || '') !== '13') {
      return refuseUpgrade(socket, 400, 'Bad Request');
    }
    if (this.mux.closed) return refuseUpgrade(socket, 503, 'Service Unavailable');
    const accept = crypto.createHash('sha1').update(key + WS_GUID).digest('base64');
    socket.write(
      'HTTP/1.1 101 Switching Protocols\r\n' +
        'Upgrade: websocket\r\nConnection: Upgrade\r\n' +
        `Sec-WebSocket-Accept: ${accept}\r\n\r\n`
    );
    const conn = new WsConn(socket, head);
    this.conns.add(conn);
    // keep_awake.js holds the display awake while any client is
    // attached: one 'session' open per upgrade, one close when it goes.
    const sessionId = `cdp-${++sessionSeq}`;
    this.emit('session', { open: true, id: sessionId });
    const client = this.mux.createClient((msg) => {
      const q = conn.queued();
      if (q > OUT_HARD) {
        this.emit('log', `CDP client is ${q >> 20} MB behind; disconnecting it.`);
        conn.close(1013);
        return;
      }
      if (q > OUT_SOFT && typeof msg.id !== 'number' && SHEDDABLE.test(String(msg.method))) {
        client.shed = (client.shed || 0) + 1;
        return;
      }
      conn.sendText(JSON.stringify(msg));
    });
    conn.on('message', (text) => client.send(text));
    conn.on('close', () => {
      this.conns.delete(conn);
      this.emit('session', { open: false, id: sessionId });
      client.close();
    });
    client.on('close', () => conn.close(1011));
  }
}

module.exports = {
  PipeTransport,
  Multiplexer,
  CdpGate,
  WsConn,
  mintToken,
  bearerMatches
};
