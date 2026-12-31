// Remote terminal — Neo runs shell commands on THIS machine, as the signed-in
// user, only when the device's owner turned "Terminal" on for it in Neo
// (Settings → My devices). Added 0.8.3 (builds + tests on the
// Mac mini without someone at the keyboard).
//
// Shape: outbound-only, like the iMessage relay. The app long-polls
// POST /api/desktop/commands/poll with its device token; the server holds the
// request up to ~25s and hands back any queued commands plus this device's
// current permission map. Output streams back to /api/desktop/commands/report
// every few seconds, then a final exit code. No port opens on the machine.
//
// Two locks the server can't override:
//   * the LOCAL pause (tray "Pause remote terminal", cfg.terminalPaused) —
//     while paused this loop doesn't even ask for work;
//   * sudo is refused here unless the server says "admin" is on, and even
//     then it is `sudo -n`: if the OS wants a password, the command fails
//     instead of hanging on a prompt nobody can answer.
'use strict';

const { spawn } = require('child_process');
const { EventEmitter } = require('events');
const os = require('os');
const path = require('path');
const config = require('./config');

const FLUSH_MS = 3000;
const MAX_PARALLEL = 2;
const SUDO_RE = /(^|[\s;&|(`$])sudo(\s|$)/;

function shellFor(command) {
  if (process.platform === 'win32') {
    return ['powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', command]];
  }
  // Login shell so PATH has Homebrew, Xcode tools, nvm, etc.
  const sh = process.platform === 'darwin' ? '/bin/zsh' : '/bin/bash';
  return [sh, ['-lc', command]];
}

function expandCwd(cwd) {
  if (!cwd) return os.homedir();
  if (cwd === '~') return os.homedir();
  if (cwd.startsWith('~/')) return path.join(os.homedir(), cwd.slice(2));
  return cwd;
}

class TerminalRunner extends EventEmitter {
  constructor() {
    super();
    this.running = new Map();
    this.permissions = {};
    this.lastPollAt = null;
    this.lastError = null;
    this._stop = false;
  }

  status() {
    const cfg = config.load();
    return {
      paused: !!cfg.terminalPaused,
      allowed: !!this.permissions.terminal,
      admin: !!this.permissions.admin,
      running: this.running.size,
      lastPollAt: this.lastPollAt,
      lastError: this.lastError
    };
  }

  _log(line) { this.emit('log', line); }

  start() {
    if (this._loop) return;
    this._stop = false;
    this._loop = this._run().catch((e) => this._log('terminal loop died: ' + e));
  }

  killAll(why) {
    for (const r of this.running.values()) r.kill(why);
  }

  stop() {
    this._stop = true;
    this.killAll('stopped by the app');
  }

  async _post(cfg, route, body, timeoutMs) {
    const res = await fetch(require('./server').base(cfg) + route, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(Object.assign({ secret: cfg.secret }, body)),
      signal: AbortSignal.timeout(timeoutMs)
    });
    if (res.status !== 200) throw new Error(route + ' HTTP ' + res.status);
    return res.json().catch(() => ({}));
  }

  async _run() {
    let backoff = 5000;
    while (!this._stop) {
      const cfg = config.load();
      // Not paired, paused locally, or busy: don't ask for more work.
      if (!cfg.secret || cfg.terminalPaused || this.running.size >= MAX_PARALLEL) {
        await sleep(cfg.terminalPaused ? 15000 : 5000);
        continue;
      }
      try {
        // Not allowed server-side yet: poll without holding, every 30s, just
        // to learn when the owner turns it on.
        const wait = !!this.permissions.terminal;
        const data = await this._post(cfg, '/api/desktop/commands/poll', { wait }, 40000);
        this.lastPollAt = Date.now();
        this.lastError = null;
        backoff = 5000;
        const was = this.permissions.terminal;
        this.permissions = data.permissions || {};
        if (was !== this.permissions.terminal) {
          this._log('Remote terminal ' + (this.permissions.terminal ? 'ENABLED' : 'disabled') + ' by the device owner.');
          this.emit('status', this.status());
        }
        for (const c of data.commands || []) {
          try { this._exec(cfg, c); } catch (e) { this._log('command ' + (c && c.id) + ' failed to start: ' + e); }
        }
        if (!wait) await sleep(30000);
      } catch (e) {
        this.lastError = String(e && e.message ? e.message : e);
        await sleep(backoff);
        backoff = Math.min(backoff * 2, 120000);
      }
    }
    this._loop = null;
  }

  _exec(cfg, c) {
    const id = c.id;
    let buf = '';
    let finished = false;
    let flush = null;
    let timer = null;
    const report = async (extra) => {
      const chunk = buf; buf = '';
      try {
        await this._post(cfg, '/api/desktop/commands/report', Object.assign({ id, chunk }, extra), 20000);
      } catch (e) {
        if (!extra) buf = chunk + buf; // retry the chunk on the next flush
        else this._log('report failed for ' + id + ': ' + e);
      }
    };
    const finish = (code, error) => {
      if (finished) return;
      finished = true;
      if (flush) clearInterval(flush);
      if (timer) clearTimeout(timer);
      this.running.delete(id);
      this.emit('status', this.status());
      report({ done: true, exit_code: code, error: error || null });
      this._log(`command ${id} finished: exit ${code}${error ? ' (' + error + ')' : ''}`);
    };

    let command = String(c.command || '');
    if (SUDO_RE.test(command)) {
      if (!this.permissions.admin) {
        this.running.set(id, { kill() {} });
        return finish(126, 'administrator (sudo) is off for this device');
      }
      command = command.replace(/(^|[\s;&|(`$])sudo(\s)/g, '$1sudo -n$2');
    }
    this._log(`running ${id}: ${command.slice(0, 120)}`);
    const [bin, args] = shellFor(command);
    let child;
    try {
      child = spawn(bin, args, {
        cwd: expandCwd(c.cwd),
        env: Object.assign({}, process.env, { NEO_REMOTE_COMMAND: id, CI: '1' }),
        detached: process.platform !== 'win32',
        stdio: ['ignore', 'pipe', 'pipe']
      });
    } catch (e) {
      this.running.set(id, { kill() {} });
      return finish(127, 'spawn failed: ' + e.message);
    }
    const kill = (why) => {
      try {
        if (process.platform === 'win32') spawn('taskkill', ['/pid', String(child.pid), '/T', '/F']);
        else process.kill(-child.pid, 'SIGKILL');
      } catch (_) { /* already gone */ }
      buf += `\n[neo] killed: ${why}\n`;
    };
    this.running.set(id, { kill });
    this.emit('status', this.status());
    child.stdout.on('data', (d) => { buf += d.toString(); });
    child.stderr.on('data', (d) => { buf += d.toString(); });
    flush = setInterval(() => { if (buf) report(); }, FLUSH_MS);
    timer = setTimeout(() => kill(`timed out after ${c.timeout_secs}s`),
      Math.max(5, Number(c.timeout_secs) || 600) * 1000);
    child.on('error', (e) => finish(127, 'spawn error: ' + e.message));
    child.on('close', (code, signal) => finish(code == null ? 137 : code, signal ? 'signal ' + signal : null));
  }
}

function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

module.exports = { TerminalRunner, shellFor, SUDO_RE };
