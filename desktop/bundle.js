'use strict';
// Which app bundle an update archive holds, and how it goes into the
// install that is RUNNING — pure fs logic, no Electron, so it is testable.
//
// The desktop app was packaged as "Echo" (Echo.app / Neo\Echo.exe) through
// 0.6.x and is packaged as "Neo" from 0.7.0 (an
// instance with a different product name got a window, a tray and an Info.plist that
// all said Echo). How an existing install moves over:
//
//   - macOS (0.8.1): a Neo.app archive REPLACES an Echo.app
//     install. Finder, the Dock and the menu bar show the bundle's FILE
//     name, so keeping /Applications/Echo.app left a Mac that said "Echo"
//     forever while running Neo. The new bundle goes in as a sibling
//     Neo.app, the old Echo.app is moved aside and removed (never two apps
//     side by side), and the relaunch names Neo.app. An Echo.app archive
//     (what a 0.6.x updater can take) still swaps in at the existing path.
//   - Windows: the INSTALL PATH stays what it is (…\Programs\Echo); the
//     new exe is renamed to the installed exe's name, so the Start-menu
//     shortcut and the uninstall entry keep resolving.
const fs = require('fs');
const path = require('path');

// Newest name first: an archive is expected to hold exactly one of these.
const BUNDLE_NAMES = ['Neo', 'Echo'];

// The mac .app inside an extracted archive: { app, exeName } or null.
function stagedMacBundle(staging) {
  for (const name of BUNDLE_NAMES) {
    const app = path.join(staging, `${name}.app`);
    const macos = path.join(app, 'Contents', 'MacOS');
    if (!fs.existsSync(macos)) continue;
    // The packager names the executable after the product; trust the
    // directory over the convention when they disagree.
    const exe = fs.existsSync(path.join(macos, name))
      ? name
      : (fs.readdirSync(macos).find((f) => !f.startsWith('.')) || null);
    if (exe) return { app, exeName: exe };
  }
  return null;
}

// The windows app dir inside an extracted archive: { dir, exeName } or null.
function stagedWinBundle(staging) {
  for (const name of BUNDLE_NAMES) {
    const dir = path.join(staging, name);
    if (fs.existsSync(path.join(dir, `${name}.exe`))) {
      return { dir, exeName: `${name}.exe` };
    }
  }
  return null;
}

// The executable to relaunch once a mac bundle's contents are swapped in at
// the KEPT install path `root`.
function macExecPath(root, exeName) {
  return path.join(root, 'Contents', 'MacOS', exeName);
}

// Where a staged mac bundle goes, given the RUNNING install at `root`:
// a Neo.app replaces an Echo.app at the sibling path .../Neo.app; anything
// else keeps the running path (a user-renamed bundle is left as named).
function macTargetPath(root, stagedApp) {
  if (path.basename(stagedApp) === 'Neo.app' && path.basename(root) === 'Echo.app') {
    return path.join(path.dirname(root), 'Neo.app');
  }
  return root;
}

// "Echo" for /Applications/Echo.app, "Neo" for .../Neo.app, null otherwise.
function macBundleName(root) {
  const m = /^(.+)\.app$/.exec(path.basename(root || ''));
  return m ? m[1] : null;
}

// Rename the staged windows exe to the name the install already uses, so the
// Start-menu/Desktop shortcuts and the uninstall entry keep pointing at a
// real file. Returns the exe name the swapped-in install will have.
function adoptWinExeName(staged, installedExeName) {
  const want = installedExeName || staged.exeName;
  if (want.toLowerCase() !== staged.exeName.toLowerCase()) {
    fs.renameSync(path.join(staged.dir, staged.exeName), path.join(staged.dir, want));
  }
  return want;
}

// Is this a packaged desktop exe (vs `electron.exe` from a dev checkout)?
function isInstalledWinExe(execPath) {
  const base = path.basename(execPath || '').toLowerCase();
  return BUNDLE_NAMES.some((n) => base === `${n.toLowerCase()}.exe`);
}

// Uninstallers the installers write into the install dir; a dir swap must
// carry whichever is there.
const WIN_UNINSTALLERS = BUNDLE_NAMES.map((n) => `Uninstall ${n}.exe`);

// The bundle id from an Info.plist's text (XML; the packager writes XML).
// null when it is not there: the caller must not guess one.
function plistBundleId(xml) {
  const m = /<key>CFBundleIdentifier<\/key>\s*<string>([^<]+)<\/string>/.exec(String(xml || ''));
  const id = m ? m[1].trim() : '';
  return /^[A-Za-z0-9.\-]+$/.test(id) ? id : null;
}

// The oldest macOS this bundle runs on ("13.0"), or null when it names none.
function plistMinimumSystem(xml) {
  const m = /<key>LSMinimumSystemVersion<\/key>\s*<string>([^<]+)<\/string>/.exec(String(xml || ''));
  const v = m ? m[1].trim() : '';
  return /^\d+(\.\d+){0,2}$/.test(v) ? v : null;
}

// How the Mac signs a bundle it was handed (the self-updater; install.sh does
// the same two steps in shell).
//
// macOS keeps privacy grants (Accessibility, Screen Recording, Full Disk
// Access, Automation) against the app's DESIGNATED REQUIREMENT. A plain
// `codesign --sign -` (ad-hoc) has none, so macOS uses the cdhash: "this exact
// build". Every update is a new build, so every update silently voided every
// grant while System Settings kept showing the switch ON, and the setup card
// asked the user for all of them again.
//
// Step 1 signs everything ad-hoc (nested helpers and frameworks need a valid
// signature on Apple Silicon). Step 2 re-signs ONLY the outer bundle (no
// --deep: the helpers keep their own identifiers) with an explicit designated
// requirement naming the bundle id, which every future build satisfies, so a
// grant given once survives updates. Without a readable bundle id there is no
// step 2 (the caller logs it): the app still launches, as before.
function macSignSteps(app, bundleId) {
  const steps = [['--force', '--deep', '--sign', '-', app]];
  if (bundleId) {
    steps.push(['--force', '--sign', '-', '-r', `=designated => identifier "${bundleId}"`, app]);
  }
  return steps;
}

// Does the bundle already carry a REAL Developer ID signature? (
// Apple milestone 1.) Once releases are Developer ID signed and
// notarized on the server, the ad-hoc re-sign above would DESTROY that
// signature: Gatekeeper's notarization ticket no longer matches, and the TCC
// grants (keyed to team id + bundle id) are lost again, which is the whole
// reason to sign. So the updater keeps a bundle untouched when this is true.
//
// `dv` is what `codesign -dv --verbose=2 <app>` prints (to STDERR);
// `verifyStatus` is the exit status of `codesign --verify --deep --strict`.
// True only when ALL hold: the leaf authority is "Developer ID Application:",
// a real TeamIdentifier is set, the signature is not ad hoc, and the whole
// bundle verifies. Anything else (unsigned, ad hoc, the Linux-packaged
// bundle whose seal is broken, Apple Development) keeps today's ad-hoc path.
function hasDeveloperIdSignature(dv, verifyStatus) {
  const text = String(dv || '');
  if (verifyStatus !== 0) return false;
  if (/^Signature=adhoc\s*$/m.test(text)) return false;
  const leaf = /^Authority=(.*)$/m.exec(text);
  if (!leaf || !/^Developer ID Application: .+\([A-Z0-9]{10}\)\s*$/.test(leaf[1])) return false;
  const team = /^TeamIdentifier=(.*)$/m.exec(text);
  return !!team && /^[A-Z0-9]{10}$/.test(team[1].trim());
}

// The codesign calls the updater makes for a staged bundle: none when it is
// already Developer ID signed (keep it), else the ad-hoc steps.
function macSignPlan(app, bundleId, dv, verifyStatus) {
  return hasDeveloperIdSignature(dv, verifyStatus) ? [] : macSignSteps(app, bundleId);
}

// The team id of a VALID Developer ID signature, else null.
function developerIdTeam(dv, verifyStatus) {
  if (!hasDeveloperIdSignature(dv, verifyStatus)) return null;
  return /^TeamIdentifier=(.*)$/m.exec(String(dv))[1].trim();
}

// A short label for the heartbeat ("developer-id:ABCDE12345", "adhoc",
// "unsigned", "other"), from `codesign -dv` output alone (no verify: this is
// a report, not a trust decision).
function macSignatureLabel(dv) {
  const text = String(dv || '');
  if (/^Signature=adhoc\s*$/m.test(text)) return 'adhoc';
  const leaf = /^Authority=(.*)$/m.exec(text);
  const team = /^TeamIdentifier=([A-Z0-9]{10})\s*$/m.exec(text);
  if (leaf && /^Developer ID Application: /.test(leaf[1]) && team) return 'developer-id:' + team[1];
  if (/not signed at all/.test(text)) return 'unsigned';
  return text.trim() ? 'other' : 'unknown';
}

// What the updater does to a staged bundle, given BOTH signatures.
// macSignPlan above only looked at the update, so a Mac running a Developer
// ID signed + notarized build (the DMG) that was handed an ad-hoc or unsigned
// archive re-signed it ad hoc and swapped it in: the install silently lost
// its Developer ID signature, its notarization, and the TCC grants tied to
// the team id. Now:
//   update Developer ID, same team (or running not Developer ID) -> 'keep'
//   update Developer ID, running Developer ID of ANOTHER team     -> 'refuse'
//   update not Developer ID, running Developer ID                 -> 'refuse'
//       (unless allowDowngrade: NEO_DESKTOP_ALLOW_SIGNATURE_DOWNGRADE=1)
//   update not Developer ID, running not Developer ID             -> 'adhoc'
// o = {app, bundleId, stagedDv, stagedVerify, runningDv, runningVerify,
//      allowDowngrade}. Returns {action, steps, reason}.
function macUpdateSignDecision(o) {
  const staged = developerIdTeam(o.stagedDv, o.stagedVerify);
  const running = developerIdTeam(o.runningDv, o.runningVerify);
  if (staged) {
    if (running && running !== staged) {
      return { action: 'refuse', steps: [],
        reason: `update refused: signed by Developer ID team ${staged}, this app is team ${running}` };
    }
    return { action: 'keep', steps: [], reason: null };
  }
  if (running && !o.allowDowngrade) {
    return { action: 'refuse', steps: [],
      reason: `update refused: this app is Developer ID signed (team ${running}) and the update is not; ` +
        'installing it would replace the signed app with an ad-hoc one (publish a Developer ID signed build)' };
  }
  return { action: 'adhoc', steps: macSignSteps(o.app, o.bundleId),
    reason: running ? `downgrading Developer ID (team ${running}) to ad hoc, as allowed` : null };
}

module.exports = {
  plistBundleId,
  plistMinimumSystem,
  macSignSteps,
  hasDeveloperIdSignature,
  macSignPlan,
  developerIdTeam,
  macSignatureLabel,
  macUpdateSignDecision,
  BUNDLE_NAMES,
  WIN_UNINSTALLERS,
  stagedMacBundle,
  stagedWinBundle,
  macExecPath,
  macTargetPath,
  macBundleName,
  adoptWinExeName,
  isInstalledWinExe
};
