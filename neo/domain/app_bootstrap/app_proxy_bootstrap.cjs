/* Teach a Node service app how to reach the outside world.
 *
 * A kind="service" app runs under IPAddressDeny=any (loopback excepted), so
 * its ONLY way out is the per-app egress proxy on 127.0.0.1 — the same
 * allow-list the sandboxed automations get. Node does not help: nothing in
 * core has ever honoured HTTP_PROXY. `node:http` and `node:https` ignore it,
 * and so does the global `fetch`, which is undici compiled into the binary
 * and unreachable from userland on Node 20 (verified v20.20.2:
 * `require("undici")` is MODULE_NOT_FOUND).
 *
 * So this preload (NODE_OPTIONS=--require) does two things:
 *
 *   1. installs a CONNECT-tunnelling agent as http/https globalAgent, which
 *      covers node:http(s) and every library built on them (axios, got,
 *      node-fetch, knex's pg driver over http, the ClickUp SDK);
 *   2. if the app BUNDLES undici itself, routes global fetch through its
 *      ProxyAgent as well.
 *
 * If the app uses global fetch and does NOT bundle undici, the call is not
 * proxied — it is blackholed by IPAddressDeny and hangs to its own timeout.
 * That is a silent failure, so we make it loud: fetch is wrapped to throw
 * with the fix in the message rather than hang.
 */
'use strict';

const http = require('node:http');
const https = require('node:https');
const net = require('node:net');
const tls = require('node:tls');
const { URL } = require('node:url');

const PROXY = process.env.HTTPS_PROXY || process.env.https_proxy ||
              process.env.HTTP_PROXY || process.env.http_proxy || '';
const NO_PROXY = (process.env.NO_PROXY || process.env.no_proxy || '')
  .split(',').map((s) => s.trim().toLowerCase()).filter(Boolean);

function direct(host) {
  const h = String(host || '').toLowerCase();
  return !PROXY || NO_PROXY.some((n) => h === n || h.endsWith('.' + n));
}

/** Open a tunnel through the proxy and hand back the socket. */
function connectThrough(proxy, host, port, cb) {
  const sock = net.connect({ host: proxy.hostname, port: Number(proxy.port || 80) });
  sock.once('error', cb);
  sock.once('connect', () => {
    const hostport = `${host}:${port}`;
    sock.write(`CONNECT ${hostport} HTTP/1.1\r\nHost: ${hostport}\r\n\r\n`);
    let head = '';
    const onData = (chunk) => {
      head += chunk.toString('latin1');
      if (head.indexOf('\r\n\r\n') === -1) return;
      sock.removeListener('data', onData);
      const status = Number((head.split(' ')[1] || '0'));
      if (status !== 200) {
        sock.destroy();
        // 403 is the allow-list, and that is a configuration answer, not a
        // network blip: say which host and where the list lives.
        return cb(new Error(
          `egress proxy refused ${hostport} (HTTP ${status}). Add its domain ` +
          `to this app's egress_domains if it should be reachable.`));
      }
      cb(null, sock);
    };
    sock.on('data', onData);
  });
}

class TunnelAgent extends https.Agent {
  createConnection(opts, cb) {
    const host = opts.host || opts.hostname;
    const port = Number(opts.port || 443);
    if (direct(host)) return net.connect(opts, cb);
    const proxy = new URL(PROXY);
    connectThrough(proxy, host, port, (err, sock) => {
      if (err) return cb(err);
      cb(null, tls.connect({ socket: sock, servername: host, ...(opts.tlsOpts || {}) }));
    });
  }
}

class PlainAgent extends http.Agent {
  createConnection(opts, cb) {
    const host = opts.host || opts.hostname;
    if (direct(host)) return net.connect(opts, cb);
    const proxy = new URL(PROXY);
    // Plain HTTP goes through CONNECT too, so one code path covers both and
    // the proxy never has to rewrite a request line.
    connectThrough(proxy, host, Number(opts.port || 80), cb);
  }
}

if (PROXY) {
  https.globalAgent = new TunnelAgent({ keepAlive: true });
  http.globalAgent = new PlainAgent({ keepAlive: true });

  let dispatched = false;
  try {
    // Only resolvable if the APP shipped undici. Core's copy is not exposed.
    //
    // Resolve from the RELEASE TREE, not from here. This file is bind-mounted
    // at <IN_APP>/proxy-bootstrap.cjs, so a bare require('undici') walks
    // <IN_APP>/node_modules -> /opt/node_modules -> /node_modules and
    // finds nothing, whatever the app ships: the hook could never fire
    // (caught by the first app that actually needed it). The app
    // puts a bundled copy at <release>/node_modules/undici/.
    const rel = process.env.NEO_APP_RELEASE || process.env.ECHO_APP_RELEASE || '/opt/neo-app/release'; // install-path-ok: in-sandbox mount (app_runner.IN_APP), not a host path
    const undici = require(require.resolve('undici', { paths: [rel] }));
    undici.setGlobalDispatcher(new undici.ProxyAgent(PROXY));
    dispatched = true;
  } catch (_) { /* no bundled undici — fall through to the loud wrapper */ }

  if (!dispatched && typeof globalThis.fetch === 'function') {
    const unproxied = globalThis.fetch;
    globalThis.fetch = function echoFetch(input, init) {
      const url = typeof input === 'string' ? input : (input && input.url) || '';
      let host = '';
      try { host = new URL(url).hostname; } catch (_) { /* relative/odd */ }
      if (host && !direct(host)) {
        return Promise.reject(new Error(
          `fetch("${host}") cannot be proxied: Node ${process.versions.node} ` +
          `builds undici in and userland cannot reach it, so HTTP(S)_PROXY is ` +
          `ignored and IPAddressDeny blackholes the call. Either bundle undici ` +
          `(this preload will then route fetch automatically) or use ` +
          `node:https, which is proxied.`));
      }
      return unproxied.call(this, input, init);
    };
  }
  // NEO_ canonical + ECHO_ MIRROR (lane neoenv) for app code that reads the old name.
  process.env.NEO_EGRESS_READY = process.env.ECHO_EGRESS_READY = dispatched ? 'agents+undici' : 'agents';
}
