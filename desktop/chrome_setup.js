'use strict';
// Install Google Chrome when the machine doesn't have one.
//
// The bridge IS a Chrome; on a fresh Windows box there isn't one, and until
// now that was a dead end the person had to read and fix themselves ("Google
// Chrome not found. Install Chrome, or set chromePath in …" — Avery's Windows
// VM). A regular person installing Neo should not have to know
// what Chrome is, so the app fetches Google's own offline installer and runs
// it per-user.
//
// Per-user, no admin: ChromeStandaloneSetup*.exe run WITHOUT elevation
// installs into %LOCALAPPDATA%\Google\Chrome\Application — exactly where the
// bridge already looks. Nothing here ever prompts for a password.
//
// Windows only. On macOS/Linux this no-ops and the caller surfaces the usual
// "install Chrome" message: a .dmg has to be mounted and dragged, and a Mac
// without Chrome is not the install path we ship to.

const fs = require('fs');
const os = require('os');
const path = require('path');
const https = require('https');
const { spawn } = require('child_process');

// Google's offline ("standalone") installers. These are the full packages —
// the small ChromeSetup.exe stub is a downloader that needs its own network
// round trip and reports nothing useful when it fails.
//
// The URL MUST carry Google's install tag (appguid=Chrome, needsadmin=false):
// the bare chrome/install/ ChromeStandaloneSetup64.exe URL is
// untagged, installs only GoogleUpdater, exits 0 and leaves no chrome.exe
// (Windows VM).
const TAGGED = 'https://dl.google.com/tag/s/appguid%3D%7B8A69D345-D564-463C-AFF1-A69D9E530F96%7D%26iid%3D%7B00000000-0000-0000-0000-000000000000%7D%26lang%3Den%26browser%3D3%26usagestats%3D0%26appname%3DGoogle%2520Chrome%26needsadmin%3Dfalse/update2/installers/';
const INSTALLERS = {
  x64: TAGGED + 'ChromeStandaloneSetup64.exe',
  arm64: TAGGED + 'ChromeStandaloneSetupArm64.exe'
};

// One attempt at a time, and don't re-download ~170MB on every bridge restart
// backoff: a failure is sticky for half an hour.
let inFlight = null;
let failedUntil = 0;

/** The architecture of WINDOWS, not of this process.
 *
 *  Neo ships a single win32-x64 build, which on an ARM64 machine runs under
 *  emulation — process.arch says 'x64' there (Avery's Windows 11 ARM VM
 *  registered as arch x64). Windows itself tells the truth via
 *  PROCESSOR_ARCHITEW6432, which is set only for an emulated/WOW process and
 *  holds the NATIVE architecture. Installing the x64 Chrome on an ARM64
 *  machine would work, but it would run emulated and slowly, for no reason. */
function windowsArch() {
  const env = process.env;
  const native = (env.PROCESSOR_ARCHITEW6432 || env.PROCESSOR_ARCHITECTURE || '').toUpperCase();
  if (native === 'ARM64') return 'arm64';
  return 'x64';
}

function fmtMB(bytes) {
  return (bytes / (1024 * 1024)).toFixed(0) + 'MB';
}

/** GET to a file, following redirects (dl.google.com 302s to its CDN). */
function download(url, dest, log, depth = 0) {
  return new Promise((resolve, reject) => {
    if (depth > 5) return reject(new Error('too many redirects'));
    const req = https.get(url, { timeout: 60000 }, (res) => {
      const code = res.statusCode || 0;
      if (code >= 300 && code < 400 && res.headers.location) {
        res.resume();
        const next = new URL(res.headers.location, url).toString();
        return resolve(download(next, dest, log, depth + 1));
      }
      if (code !== 200) {
        res.resume();
        return reject(new Error(`download failed: HTTP ${code}`));
      }
      const total = parseInt(res.headers['content-length'] || '0', 10);
      let got = 0;
      let lastPct = -1;
      const out = fs.createWriteStream(dest);
      res.on('data', (chunk) => {
        got += chunk.length;
        if (total) {
          const pct = Math.floor((got / total) * 100);
          // Every 20% — this takes a couple of minutes on a slow line and
          // total silence reads as a hang.
          if (pct >= lastPct + 20) {
            lastPct = pct;
            log(`Downloading Chrome… ${pct}% (${fmtMB(got)} of ${fmtMB(total)})`);
          }
        }
      });
      res.pipe(out);
      out.on('error', reject);
      out.on('finish', () => {
        out.close(() => {
          if (total && got !== total) {
            return reject(new Error(`download truncated (${got} of ${total} bytes)`));
          }
          resolve(got);
        });
      });
    });
    req.on('timeout', () => req.destroy(new Error('download timed out')));
    req.on('error', reject);
  });
}

function runInstaller(exe, log) {
  return new Promise((resolve, reject) => {
    // /silent /install = no UI, no browser launch, no desktop clutter.
    const proc = spawn(exe, ['/silent', '/install'], { stdio: 'ignore', windowsHide: true });
    const timer = setTimeout(() => {
      try {
        proc.kill();
      } catch (_e) {
        /* ignore */
      }
      reject(new Error('Chrome installer did not finish within 10 minutes'));
    }, 10 * 60 * 1000);
    proc.on('error', (e) => {
      clearTimeout(timer);
      reject(e);
    });
    proc.on('exit', (code) => {
      clearTimeout(timer);
      log(`Chrome installer finished (exit ${code}).`);
      // The installer's own exit code is advisory: what matters is whether a
      // chrome.exe now exists, which the caller re-detects.
      resolve(code);
    });
  });
}

/** Make sure a Chrome exists, installing one if not.
 *
 *  @param detect  () => string|null — the bridge's own path detection, so
 *                 there is exactly one definition of "is Chrome here".
 *  @returns the chrome path, or null if we couldn't get one. Never throws. */
async function ensureChrome({ detect, log, allow = true } = {}) {
  const say = typeof log === 'function' ? log : () => {};
  const found = detect();
  if (found) return found;
  if (process.platform !== 'win32') return null;
  if (allow === false) {
    say('Chrome is missing and autoInstallChrome is off — not installing it.');
    return null;
  }
  if (Date.now() < failedUntil) {
    say('Chrome is missing; the last install attempt failed, waiting before retrying.');
    return null;
  }
  if (inFlight) return inFlight;

  inFlight = (async () => {
    const arch = windowsArch();
    const url = INSTALLERS[arch];
    const exe = path.join(os.tmpdir(), `NeoChromeSetup-${arch}.exe`);
    try {
      say(`No Chrome on this machine. Installing Google Chrome (${arch}) — this takes a few minutes.`);
      const bytes = await download(url, exe, say);
      say(`Downloaded Chrome installer (${fmtMB(bytes)}). Installing…`);
      await runInstaller(exe, say);
      // The installer can return a moment before the files settle.
      for (let i = 0; i < 30; i++) {
        const p = detect();
        if (p) {
          say(`Chrome is installed: ${p}`);
          return p;
        }
        await new Promise((r) => setTimeout(r, 2000));
      }
      throw new Error('Chrome still not found after the installer ran');
    } catch (e) {
      failedUntil = Date.now() + 30 * 60 * 1000;
      say('Could not install Chrome automatically: ' + (e && e.message ? e.message : e));
      return null;
    } finally {
      try {
        fs.unlinkSync(exe);
      } catch (_e) {
        /* ignore */
      }
      inFlight = null;
    }
  })();
  return inFlight;
}

module.exports = { ensureChrome, windowsArch, download, INSTALLERS };
