/* Hand a Node service app its secret, without the secret ever being in the
 * unit file.
 *
 * systemd's LoadCredential= reads the file AS ROOT at start and copies it
 * into a tmpfs directory owned by User=, mode 0400, exported as %d. That is
 * strictly better than Environment= (which `systemctl show` prints) and than
 * EnvironmentFile= (whose values land in the environment of every child
 * process and in any crash reporter that serialises it).
 *
 * But an app written for a PaaS reads process.env, and we are not forking a
 * vendor's server to change that. So this preload reads the credential and
 * splats it in, before anything else loads:
 *
 *   - JSON object  {"DATABASE_URL": "...", "CLICKUP_API_TOKEN": "..."}
 *   - or KEY=value lines, # comments allowed
 *
 * Two rules it will not bend:
 *
 *   1. RESERVED keys are never set from the credential. The unit's own
 *      values decide where the app listens and how it reaches the network;
 *      a secret file that could rewrite NODE_OPTIONS or the proxy variables
 *      would be a credential that edits its own sandbox.
 *   2. An existing env var WINS. The unit is the operator's statement and
 *      the credential is data; data does not overrule the operator.
 *
 * A malformed credential is loud. Failing to start beats starting with the
 * previous deploy's connection string.
 */
'use strict';

const fs = require('node:fs');

const RESERVED = new Set([
  'PATH', 'HOME', 'USER', 'SHELL', 'PWD',
  'NODE_OPTIONS', 'NODE_ENV', 'LD_PRELOAD', 'LD_LIBRARY_PATH',
  'PORT', 'HOST',
  'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY',
  'http_proxy', 'https_proxy', 'no_proxy',
]);

/** KEY is a plain env name; anything else is a typo or an injection. */
const KEY_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;

function parse(text) {
  const trimmed = text.trim();
  if (!trimmed) return {};
  if (trimmed.startsWith('{')) {
    const obj = JSON.parse(trimmed);
    if (obj === null || typeof obj !== 'object' || Array.isArray(obj)) {
      throw new Error('credential JSON must be an object of KEY: value');
    }
    return obj;
  }
  const out = {};
  for (const raw of trimmed.split('\n')) {
    const line = raw.trim();
    if (!line || line.startsWith('#')) continue;
    const eq = line.indexOf('=');
    if (eq < 1) continue;
    let value = line.slice(eq + 1).trim();
    if ((value.startsWith('"') && value.endsWith('"') && value.length > 1) ||
        (value.startsWith("'") && value.endsWith("'") && value.length > 1)) {
      value = value.slice(1, -1);
    }
    out[line.slice(0, eq).trim()] = value;
  }
  return out;
}

function load(path) {
  const data = parse(fs.readFileSync(path, 'utf8'));
  const applied = [];
  const refused = [];
  for (const [key, value] of Object.entries(data)) {
    if (!KEY_RE.test(key) || RESERVED.has(key)) { refused.push(key); continue; }
    if (process.env[key] !== undefined) continue;       // the unit wins
    if (value === null || typeof value === 'object') { refused.push(key); continue; }
    process.env[key] = String(value);
    applied.push(key);
  }
  return { applied, refused };
}

const PATH_ = process.env.NEO_APP_SECRETS || process.env.ECHO_APP_SECRETS;
if (PATH_) {
  const { applied, refused } = load(PATH_);          // throws = refuses to boot
  // NAMES only, never values — this goes to the journal.
  process.env.NEO_APP_SECRETS_LOADED = process.env.ECHO_APP_SECRETS_LOADED = applied.join(',');  // MIRROR(neoenv)
  if (refused.length) {
    console.error(`[echo] ignored reserved/invalid credential keys: ${refused.join(', ')}`);
  }
}

module.exports = { parse, load, RESERVED };
