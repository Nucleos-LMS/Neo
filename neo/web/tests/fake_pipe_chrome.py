"""A stand-in Chrome for the desktop bridge's node tests.

Desktop app 0.8.0+ launches Chrome with ``--remote-debugging-pipe``: the
parent writes NUL-delimited JSON on the child's fd 3 and reads replies on fd 4.
There is no TCP port, so a stub must speak the pipe. This one answers the
handful of browser-level methods the bridge and its CDP gate use, and keeps a
page list that ``FAKE_CHROME_PAGES`` (a count) seeds, so tab-holding logic can
be exercised.
"""
from __future__ import annotations

from pathlib import Path

FAKE_PIPE_CHROME = r"""#!/usr/bin/env node
'use strict';
const fs = require('fs');
let pages = [];
const n = parseInt(process.env.FAKE_CHROME_PAGES || '0', 10);
for (let i = 0; i < n; i++) pages.push({ targetId: 'P' + i, type: 'page', title: 't' + i, url: 'about:blank', attached: false });
let buf = '';
const out = fs.createWriteStream(null, { fd: 4 });
function reply(id, result) { out.write(JSON.stringify({ id, result }) + '\0'); }
const inp = fs.createReadStream(null, { fd: 3 });
inp.on('data', (d) => {
  buf += d.toString('utf8');
  let i;
  while ((i = buf.indexOf('\0')) >= 0) {
    const raw = buf.slice(0, i); buf = buf.slice(i + 1);
    let m; try { m = JSON.parse(raw); } catch (_e) { continue; }
    switch (m.method) {
      case 'Browser.getVersion':
        reply(m.id, { product: 'Chrome/stub', protocolVersion: '1.3', userAgent: 'stub', jsVersion: '0' }); break;
      case 'Target.getTargets':
        reply(m.id, { targetInfos: pages }); break;
      case 'Target.createTarget': {
        const t = { targetId: 'P' + Date.now(), type: 'page', title: '', url: (m.params && m.params.url) || 'about:blank', attached: false };
        pages.push(t); reply(m.id, { targetId: t.targetId }); break;
      }
      case 'Target.closeTarget':
        pages = pages.filter((p) => p.targetId !== (m.params && m.params.targetId));
        reply(m.id, { success: true }); break;
      case 'Target.attachToBrowserTarget':
        reply(m.id, { sessionId: 'S' + m.id }); break;
      default:
        reply(m.id, {});
    }
  }
});
inp.on('end', () => process.exit(0));
inp.on('error', () => process.exit(0));
setInterval(() => {}, 1 << 30);
"""


def write_fake_chrome(path: Path) -> Path:
    path.write_text(FAKE_PIPE_CHROME)
    path.chmod(0o755)
    return path
