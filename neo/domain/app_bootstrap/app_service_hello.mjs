/* The smallest honest kind="service" app: it binds, it answers /healthz, and
 * it makes ONE outbound call so the egress path is proven rather than assumed.
 *
 * GET /healthz   -> 200 {"ok":true}
 * GET /          -> 200 a human-readable page
 * GET /egress    -> 200 a report of what actually reached example.com through
 *                   the proxy: the node:https path (proxied by the preload)
 *                   and the global fetch path (not proxyable on Node 20).
 *
 * Stored as a service app's only file; `node server.mjs` is its start_command.
 */
import http from 'node:http';
import https from 'node:https';

const PORT = Number(process.env.PORT || 0);
const HOST = process.env.HOST || '127.0.0.1';
const PROBE = process.env.NEO_EGRESS_PROBE_URL || process.env.ECHO_EGRESS_PROBE_URL || 'https://example.com/';

function viaHttps(url) {
  return new Promise((resolve) => {
    const started = Date.now();
    const req = https.get(url, (res) => {
      res.resume();
      resolve({ ok: true, status: res.statusCode, ms: Date.now() - started });
    });
    req.setTimeout(8000, () => { req.destroy(new Error('timed out after 8s')); });
    req.on('error', (e) => resolve({ ok: false, error: String(e.message), ms: Date.now() - started }));
  });
}

async function viaFetch(url) {
  const started = Date.now();
  try {
    const res = await fetch(url, { signal: AbortSignal.timeout(8000) });
    return { ok: true, status: res.status, ms: Date.now() - started };
  } catch (e) {
    return { ok: false, error: String(e.message), ms: Date.now() - started };
  }
}

const server = http.createServer(async (req, res) => {
  const path = (req.url || '/').split('?')[0];
  const send = (code, body, type = 'application/json') => {
    const payload = typeof body === 'string' ? body : JSON.stringify(body, null, 2);
    res.writeHead(code, { 'content-type': type, 'content-length': Buffer.byteLength(payload) });
    res.end(payload);
  };
  if (path === '/healthz') return send(200, { ok: true, slug: process.env.NEO_APP_SLUG || process.env.ECHO_APP_SLUG || null });
  if (path === '/egress') {
    return send(200, {
      probe: PROBE,
      proxy: process.env.HTTPS_PROXY || null,
      preload: process.env.NEO_EGRESS_READY || process.env.ECHO_EGRESS_READY || 'not installed',
      node_https: await viaHttps(PROBE),
      global_fetch: await viaFetch(PROBE),
    });
  }
  if (path === '/') {
    return send(200,
      '<!doctype html><meta charset="utf-8"><title>Neo service app</title>' +
      '<h1>It runs.</h1><p>This is a kind="service" Neo app: files from the ' +
      'record, a process under systemd, nginx in front.</p>' +
      '<p><a href="egress">/egress</a> reports what actually got out.</p>',
      'text/html; charset=utf-8');
  }
  send(404, { error: 'not found', path });
});

server.listen(PORT, HOST, () => {
  console.log(`hello service listening on ${HOST}:${server.address().port}`);
});
for (const sig of ['SIGTERM', 'SIGINT']) {
  process.on(sig, () => server.close(() => process.exit(0)));
}
