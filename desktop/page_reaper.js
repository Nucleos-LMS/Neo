'use strict';
// Neo Desktop — IDLE PAGE REAPER
//
// WHY. The bridge Chrome is driven by Neo's server over CDP, and a server run
// that opens a page and disconnects LEAVES THE PAGE OPEN: nothing in the
// protocol closes it, and the bridge flags (--disable-renderer-backgrounding,
// --disable-background-timer-throttling, --disable-backgrounding-occluded-
// windows) keep every hidden page running at full speed. Measured
// on two Macs: Neo's own process sat at ~230-320 MB while its Chrome tree held
// 5.8-7.7 GB, ~400-870 MB per renderer, growing ~one renderer per automation
// run (one heavy checkout page alone reached 120k JS event listeners). macOS
// Force Quit bills the child Chrome to Neo, hence identical numbers.
//
// WHAT. Close page targets that are idle automation leftovers:
//   * type 'page', NO debugger session attached (nobody is driving or watching),
//   * unchanged (same url + title) for idleMs,
//   * in a MINIMIZED window (the server minimizes the windows it opens; a
//     window a person is looking at is never touched), or beyond `maxIdle`
//     idle pages in total (the oldest go first: a hard bound on the tree).
// Never touches the explainer page, about:blank or chrome:// pages.
// Cookies/profile are not affected: only the tab goes.
//
// 0.9.2: `attached` is NOT activity for pages Neo does not own.
// The server's pane session connects over CDP and auto-attaches to EVERY page,
// so while any pane was open nothing was ever reaped (measured on the Air: ~10
// renderers ~58 min old, all attached). The server now hands each heartbeat
// the targets it still claims (`neo_targets`, tab-ownership). With a FRESH
// list (<= ownedMaxAgeMs old): a page in the list is the server's to close
// (never reaped here), and a page outside it is reapable even if attached.
// With no list, or a stale one, today's rule stands: attached = active.
// A page whose screencast is running (a human watching it in the pane) is
// never reaped, list or no list.

const EXPLAINER = '/static/desktop/bridge.html';

function isProtected(t) {
  const u = String(t.url || '');
  return !u || u.startsWith('about:') || u.startsWith('chrome') ||
    u.includes(EXPLAINER);
}

class PageReaper {
  /** opts: { mux, idleMs=1800000, maxIdle=8, pollMs=60000, log, now,
   *          owned: () => ({ ids, at }) | null  (the heartbeat's neo_targets
   *          and when they arrived, on the same clock as `now`),
   *          ownedMaxAgeMs=120000 } */
  constructor(opts) {
    this.mux = opts.mux;
    this.idleMs = opts.idleMs == null ? 30 * 60 * 1000 : opts.idleMs;
    this.maxIdle = opts.maxIdle == null ? 8 : opts.maxIdle;
    this.pollMs = opts.pollMs || 60000;
    this.log = opts.log || (() => {});
    this.now = opts.now || Date.now;
    this.owned = typeof opts.owned === 'function' ? opts.owned : null;
    this.ownedMaxAgeMs = opts.ownedMaxAgeMs == null ? 2 * 60 * 1000 : opts.ownedMaxAgeMs;
    this.seen = new Map(); // targetId -> { sig, since }
    this.timer = null;
    this.closedCount = 0;
  }

  start() {
    this.stop();
    this.timer = setInterval(() => { this.sweep().catch(() => {}); }, this.pollMs);
    if (this.timer.unref) this.timer.unref();
  }

  stop() {
    if (this.timer) clearInterval(this.timer);
    this.timer = null;
  }

  async _minimized(targetId) {
    try {
      const w = await this.mux.call('Browser.getWindowForTarget', { targetId }, 3000);
      return !!(w && w.bounds && w.bounds.windowState === 'minimized');
    } catch (_e) {
      return false; // unknown = visible = untouchable
    }
  }

  /** The server's Neo-owned target ids, or null when missing or stale (then
   *  the caller falls back to attached = active). */
  _ownedIds(t) {
    try {
      const o = this.owned && this.owned();
      if (!o || o.ids == null || typeof o.at !== 'number') return null;
      if (!(t - o.at <= this.ownedMaxAgeMs)) return null;
      return new Set(Array.from(o.ids, String));
    } catch (_e) {
      return null;
    }
  }

  /** Targets with a live screencast (the pane is streaming them to a human). */
  _viewed() {
    try {
      const m = this.mux;
      return m && typeof m.screencastTargets === 'function' ? m.screencastTargets() : new Set();
    } catch (_e) {
      return new Set();
    }
  }

  /** One pass. Returns the target ids it closed. */
  async sweep() {
    const mux = this.mux;
    if (!mux || mux.closed) return [];
    const r = await mux.call('Target.getTargets', {}, 5000);
    const t = this.now();
    const live = new Set();
    const idle = [];
    const owned = this._ownedIds(t);
    const viewed = this._viewed();
    for (const info of (r.targetInfos || [])) {
      if (info.type !== 'page') continue;
      live.add(info.targetId);
      const sig = String(info.url) + '\n' + String(info.title);
      const prev = this.seen.get(info.targetId);
      // Activity: a human watching it, or (fresh ledger) Neo still owning it,
      // or (no fresh ledger) any CDP client attached, as before.
      const busy = viewed.has(info.targetId) ||
        (owned ? owned.has(info.targetId) : !!info.attached);
      if (busy || isProtected(info) || !prev || prev.sig !== sig) {
        this.seen.set(info.targetId, { sig, since: t });
        continue;
      }
      if (t - prev.since >= this.idleMs) idle.push({ info, since: prev.since });
    }
    for (const id of Array.from(this.seen.keys())) if (!live.has(id)) this.seen.delete(id);
    // Oldest idle first, so the cap sheds the stalest pages.
    idle.sort((a, b) => a.since - b.since);
    const overflow = Math.max(0, idle.length - this.maxIdle);
    const closed = [];
    for (let i = 0; i < idle.length; i++) {
      const { info } = idle[i];
      if (i >= overflow && !(await this._minimized(info.targetId))) continue;
      try {
        await mux.call('Target.closeTarget', { targetId: info.targetId }, 5000);
        this.seen.delete(info.targetId);
        closed.push(info.targetId);
        this.closedCount++;
      } catch (_e) { /* gone already, or Chrome busy: next pass */ }
    }
    if (closed.length) {
      this.log(`Closed ${closed.length} idle automation page(s) to free memory.`);
    }
    return closed;
  }
}

module.exports = { PageReaper, isProtected };
