'use strict';
// Neo Desktop — KEEP THE DISPLAY AWAKE WHILE NEO IS DRIVING OR STREAMING
//
// WHY: on a Mac whose display has slept (or whose lid
// is closed) Chrome gets no BeginFrames from the compositor, so the bridge
// browser draws NOTHING: CDP captureScreenshot times out, the pane's
// screencast never sends a frame, and the pane viewer sat on "Opening <host>..."
// forever. DOM and navigation still worked, which is why it looked like a
// server hang. The fix on this side: while any CDP client is attached to the
// bridge (a pane viewer, an automation), hold an Electron power-save blocker of
// type 'prevent-display-sleep', and give the display one wake nudge
// (`caffeinate -u`) when the first client attaches.
//
// Shape: a refcount over named holds. acquire(key) on attach, release(key) on
// detach. The blocker starts with the first hold and stops with the last one.
// Every hold also expires on its own after `maxHoldMs` (default 2 h) so a
// client that never reports its detach cannot keep a Mac awake for days.
// releaseAll() drops everything (the gate closed, the bridge restarted).
//
// No Electron import here: main.js injects `powerSaveBlocker`, so the module
// runs under plain node in tests and can never throw into the CDP gate. A
// blocker is released by the OS when the process exits, so the update path
// (update_now -> app.exit) needs nothing from this module.

const DEFAULT_MAX_HOLD_MS = 2 * 60 * 60 * 1000;

class KeepAwake {
  /** opts: { blocker: {start(type)->id, stop(id), isStarted?(id)},
   *          wake?: () => void, log?: (line) => void, maxHoldMs?: number,
   *          setTimer?, clearTimer? } */
  constructor(opts) {
    const o = opts || {};
    this.blocker = o.blocker || null;
    this.wake = o.wake || null;
    this.log = o.log || (() => {});
    this.maxHoldMs = Number(o.maxHoldMs) > 0 ? Number(o.maxHoldMs) : DEFAULT_MAX_HOLD_MS;
    this._setTimer = o.setTimer || setTimeout;
    this._clearTimer = o.clearTimer || clearTimeout;
    this.holds = new Map(); // key -> timer
    this.blockerId = null;
  }

  get count() { return this.holds.size; }

  get active() { return this.blockerId !== null; }

  acquire(key) {
    const k = String(key);
    const old = this.holds.get(k);
    if (old) this._clearTimer(old);
    const t = this._setTimer(() => {
      if (this.holds.get(k) !== t) return;
      this.log(`Keep-awake hold ${k} expired after ${Math.round(this.maxHoldMs / 60000)} min; dropping it.`);
      this.release(k);
    }, this.maxHoldMs);
    if (t && typeof t.unref === 'function') t.unref();
    this.holds.set(k, t);
    if (this.holds.size === 1 && this.blockerId === null) this._start();
  }

  release(key) {
    const k = String(key);
    const t = this.holds.get(k);
    if (t === undefined) return;
    this._clearTimer(t);
    this.holds.delete(k);
    if (this.holds.size === 0) this._stop();
  }

  releaseAll() {
    for (const t of this.holds.values()) this._clearTimer(t);
    this.holds.clear();
    this._stop();
  }

  _start() {
    if (!this.blocker) return;
    try {
      this.blockerId = this.blocker.start('prevent-display-sleep');
      this.log('Keeping the display awake while Neo is using the browser.');
    } catch (e) {
      this.blockerId = null;
      this.log(`Could not keep the display awake: ${e && e.message ? e.message : e}`);
    }
    if (this.wake) {
      try { this.wake(); } catch (_e) { /* best effort */ }
    }
  }

  _stop() {
    if (this.blockerId === null) return;
    const id = this.blockerId;
    this.blockerId = null;
    try {
      if (!this.blocker.isStarted || this.blocker.isStarted(id)) this.blocker.stop(id);
      this.log('Display may sleep again: no Neo browser session is attached.');
    } catch (_e) { /* ignore */ }
  }
}

/** macOS: assert user activity for 5 s, which turns a slept display back on.
 *  Elsewhere a no-op. Never throws. */
function macWake(spawn) {
  if (process.platform !== 'darwin') return;
  try {
    const p = (spawn || require('child_process').spawn)(
      '/usr/bin/caffeinate', ['-u', '-t', '5'], { stdio: 'ignore', detached: true });
    if (p && p.on) p.on('error', () => {});
    if (p && p.unref) p.unref();
  } catch (_e) { /* ignore */ }
}

module.exports = { KeepAwake, macWake, DEFAULT_MAX_HOLD_MS };
