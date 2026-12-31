"""desktop/page_reaper.js: idle automation pages must not pile up.

Measured: Neo Desktop's own process stayed ~300 MB while its bridge
Chrome grew to GBs, one renderer per server run that opened a page and
disconnected. The reaper closes idle, unattached pages (minimized window, or
over the cap) and never touches attached, protected or recently changed ones.
Runs the REAL page_reaper.js under node against a fake mux.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

JS = Path(__file__).resolve().parents[3] / "desktop" / "page_reaper.js"
pytestmark = pytest.mark.skipif(shutil.which("node") is None or not JS.exists(),
                                reason="node or page_reaper.js missing")

SCRIPT = r"""
const { PageReaper } = require(process.env.REAPER_JS);
let t = 0; const MIN = 60000;
function world(pages, minimized) {
  const closed = [];
  const mux = { closed: false, async call(m, p) {
    if (m === 'Target.getTargets') return { targetInfos: pages };
    if (m === 'Browser.getWindowForTarget')
      return { bounds: { windowState: minimized.has(p.targetId) ? 'minimized' : 'normal' } };
    if (m === 'Target.closeTarget') { closed.push(p.targetId);
      const i = pages.findIndex(x => x.targetId === p.targetId); if (i >= 0) pages.splice(i, 1);
      return { success: true }; }
    throw new Error(m);
  } };
  return { mux, closed };
}
const pg = (id, url, extra) => Object.assign({ targetId: id, type: 'page', url, title: id, attached: false }, extra || {});
async function run(scn) {
  const { mux, closed } = world(scn.pages, new Set(scn.min || []));
  const r = new PageReaper({ mux, idleMs: 30 * MIN, maxIdle: scn.maxIdle == null ? 8 : scn.maxIdle, now: () => t });
  t = 0; await r.sweep();            // first sight: nothing is idle yet
  t = 31 * MIN;
  if (scn.mutate) scn.mutate(scn.pages);
  await r.sweep();
  return closed;
}
(async () => {
  const out = {};
  out.minimized_idle = await run({ pages: [pg('a', 'https://x.com/1'), pg('b', 'https://x.com/2')], min: ['a'] });
  out.attached_kept = await run({ pages: [pg('a', 'https://x.com/1', { attached: true })], min: ['a'] });
  out.protected_kept = await run({ pages: [pg('a', 'about:blank'), pg('b', 'chrome://newtab/'),
    pg('c', 'https://neo.example/static/desktop/bridge.html')], min: ['a', 'b', 'c'] });
  out.changed_kept = await run({ pages: [pg('a', 'https://x.com/1')], min: ['a'],
    mutate: (p) => { p[0].url = 'https://x.com/other'; } });
  const many = []; for (let i = 0; i < 12; i++) many.push(pg('p' + i, 'https://x.com/' + i));
  out.cap = (await run({ pages: many })).length;   // none minimized: only the overflow goes
  const t2 = 5 * MIN; // not idle long enough
  const w = world([pg('a', 'https://x.com/1')], new Set(['a']));
  const r = new PageReaper({ mux: w.mux, idleMs: 30 * MIN, now: () => t2 });
  await r.sweep(); await r.sweep(); out.too_soon = w.closed;
  console.log(JSON.stringify(out));
})();
"""


def test_reaper_policy():
    import os
    env = dict(os.environ, REAPER_JS=str(JS))
    res = subprocess.run(["node", "-e", SCRIPT], capture_output=True, text=True,
                         timeout=30, env=env)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout.strip().splitlines()[-1])
    assert out["minimized_idle"] == ["a"]       # idle + minimized closes; b (visible) stays
    assert out["attached_kept"] == []
    assert out["protected_kept"] == []
    assert out["changed_kept"] == []
    assert out["cap"] == 4                      # 12 idle - maxIdle 8
    assert out["too_soon"] == []
