"""desktop 0.9.2: the page reaper ignores pane auto-attach for
pages Neo does NOT own.

Measured on the MacBook Air: ~10 bridge renderers ~58 min old were
never reaped, because the server's pane session connects over CDP and
auto-attaches to every page, so `info.attached` was true for all of them.

The fix: with a FRESH heartbeat `neo_targets` list (tab ownership), attached is
not activity for a page outside the list; a page IN the list is the server's to
close. With no list or a stale one (> 2 min), attached = active, as before. A
page whose screencast runs (a human viewing it in the pane) is never reaped.
No tab cap is added. Drives the REAL page_reaper.js and cdp_gate.js under node.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

DESK = Path(__file__).resolve().parents[3] / "desktop"
REAPER_JS = DESK / "page_reaper.js"
GATE_JS = DESK / "cdp_gate.js"
BRIDGE_JS = DESK / "bridge.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None or not REAPER_JS.exists(),
                                reason="node or page_reaper.js missing")

REAPER_SCRIPT = r"""
const { PageReaper } = require(process.env.REAPER_JS);
const MIN = 60000;
let t = 0;
function world(pages, minimized, casting) {
  const closed = [];
  const mux = { closed: false,
    screencastTargets: () => new Set(casting || []),
    async call(m, p) {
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
const pg = (id, url, extra) => Object.assign({ targetId: id, type: 'page', url, title: id, attached: true }, extra || {});
// ownedAge: ms between the heartbeat's list and the second sweep; null = no list.
async function run(scn) {
  const { mux, closed } = world(scn.pages, new Set(scn.min || scn.pages.map(p => p.targetId)), scn.casting);
  const r = new PageReaper({ mux, idleMs: 30 * MIN, now: () => t,
    owned: scn.ownedAge === null ? (() => null)
      : () => ({ ids: scn.owned || [], at: t - (scn.ownedAge || 0) }) });
  t = 0; await r.sweep();
  t = 31 * MIN; await r.sweep();
  return closed;
}
(async () => {
  const out = {};
  // The Air case: attached (pane auto-attach), idle 31 min, not Neo-owned.
  out.attached_unowned = await run({ pages: [pg('a', 'https://x.com/1')], owned: ['z'] });
  out.attached_owned = await run({ pages: [pg('a', 'https://x.com/1')], owned: ['a'] });
  out.unattached_owned = await run({ pages: [pg('a', 'https://x.com/1', { attached: false })], owned: ['a'] });
  out.no_list = await run({ pages: [pg('a', 'https://x.com/1')], ownedAge: null });
  out.stale_list = await run({ pages: [pg('a', 'https://x.com/1')], owned: [], ownedAge: 3 * MIN });
  out.fresh_edge = await run({ pages: [pg('a', 'https://x.com/1')], owned: [], ownedAge: 90 * 1000 });
  out.viewed = await run({ pages: [pg('a', 'https://x.com/1')], owned: [], casting: ['a'] });
  out.viewed_no_list = await run({ pages: [pg('a', 'https://x.com/1', { attached: false })],
    ownedAge: null, casting: ['a'] });
  out.protected = await run({ pages: [pg('a', 'about:blank'), pg('b', 'chrome://newtab/'),
    pg('c', 'https://neo.example/static/desktop/bridge.html')], owned: [] });
  out.visible_unowned = await run({ pages: [pg('a', 'https://x.com/1')], owned: [], min: [] });
  out.mixed = await run({ pages: [pg('a', 'https://x.com/1'), pg('b', 'https://x.com/2'),
    pg('c', 'https://x.com/3')], owned: ['b'], casting: ['c'] });
  // Owned list that throws must fall back to attached = active.
  { const w = world([pg('a', 'https://x.com/1')], new Set(['a']));
    const r = new PageReaper({ mux: w.mux, idleMs: 30 * MIN, now: () => t,
      owned: () => { throw new Error('boom'); } });
    t = 0; await r.sweep(); t = 31 * MIN; await r.sweep(); out.owned_throws = w.closed; }
  console.log(JSON.stringify(out));
})();
"""

GATE_SCRIPT = r"""
const { EventEmitter } = require('events');
const G = require(process.env.GATE_JS);
class FakePipe extends EventEmitter {
  constructor() { super(); this.n = 1; }
  send(m) { setImmediate(() => {
    const base = { id: m.id }; if (m.sessionId) base.sessionId = m.sessionId;
    if (m.method === 'Target.attachToBrowserTarget') return this.emit('message', { ...base, result: { sessionId: 'B' + this.n++ } });
    if (m.method === 'Target.attachToTarget') return this.emit('message', { ...base, result: { sessionId: 'P' + this.n++ } });
    this.emit('message', { ...base, result: {} });
  }); return true; }
}
const tick = () => new Promise(r => setTimeout(r, 20));
(async () => {
  const pipe = new FakePipe();
  const mux = new G.Multiplexer(pipe);
  const c = mux.createClient(() => {});
  await c.ready; await tick();
  const out = {};
  // auto-attach (flatten) to page T1 on the client's browser session
  pipe.emit('message', { sessionId: c.browserSession, method: 'Target.attachedToTarget',
    params: { sessionId: 'S1', targetInfo: { targetId: 'T1', type: 'page' } } });
  out.before = [...mux.screencastTargets()];
  c.send({ id: 1, sessionId: 'S1', method: 'Page.startScreencast', params: {} }); await tick();
  out.casting = [...mux.screencastTargets()];
  c.send({ id: 2, sessionId: 'S1', method: 'Page.stopScreencast', params: {} }); await tick();
  out.stopped = [...mux.screencastTargets()];
  c.send({ id: 3, sessionId: 'S1', method: 'Page.startScreencast', params: {} }); await tick();
  pipe.emit('message', { sessionId: c.browserSession, method: 'Target.detachedFromTarget',
    params: { sessionId: 'S1', targetId: 'T1' } }); await tick();
  out.detached = [...mux.screencastTargets()];
  // explicit attach to T2, then screencast, then the client goes away
  c.send({ id: 4, method: 'Target.attachToTarget', params: { targetId: 'T2', flatten: true } }); await tick();
  const sid = [...mux.sessions.keys()].find(s => s.startsWith('P'));
  c.send({ id: 5, sessionId: sid, method: 'Page.startScreencast', params: {} }); await tick();
  out.explicit = [...mux.screencastTargets()];
  c.close(); await tick();
  out.dropped = [...mux.screencastTargets()];
  console.log(JSON.stringify(out));
  process.exit(0);
})();
"""


def _node(script: str, **env: str) -> dict:
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True,
                         timeout=30, env=dict(os.environ, **env))
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip().splitlines()[-1])


def test_reaper_uses_neo_targets_not_attached():
    out = _node(REAPER_SCRIPT, REAPER_JS=str(REAPER_JS))
    assert out["attached_unowned"] == ["a"]     # the Air gap: now reaped
    assert out["attached_owned"] == []          # Neo's: the server closes it
    assert out["unattached_owned"] == []
    assert out["no_list"] == []                 # no list: attached = active (0.9.1)
    assert out["stale_list"] == []              # list > 2 min old: same
    assert out["fresh_edge"] == ["a"]           # 90 s old list still counts
    assert out["viewed"] == []                  # human watching in the pane
    assert out["viewed_no_list"] == []
    assert out["protected"] == []
    assert out["visible_unowned"] == []         # one idle page in a visible window: no cap fires
    assert out["mixed"] == ["a"]
    assert out["owned_throws"] == []


@pytest.mark.skipif(not GATE_JS.exists(), reason="cdp_gate.js missing")
def test_gate_tracks_screencast_targets():
    out = _node(GATE_SCRIPT, GATE_JS=str(GATE_JS))
    assert out["before"] == []
    assert out["casting"] == ["T1"]
    assert out["stopped"] == []
    assert out["detached"] == []
    assert out["explicit"] == ["T2"]
    assert out["dropped"] == []


def test_bridge_feeds_heartbeat_neo_targets_to_reaper():
    src = BRIDGE_JS.read_text()
    assert "Array.isArray(data.neo_targets)" in src
    assert "owned: () => this._neoTargets" in src
    assert "at: Date.now()" in src
