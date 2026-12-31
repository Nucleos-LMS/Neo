'use strict';
// shell.openExternal hands a URL to the OS,
// and the OS opens ANY registered scheme (file:, smb:, a custom app's
// handler). A page in the main window decides which URL that is, so only
// web links and mail links ever leave the app.
const SAFE_SCHEMES = new Set(['https:', 'http:', 'mailto:']);

function isSafeExternal(url) {
  try {
    return SAFE_SCHEMES.has(new URL(String(url)).protocol);
  } catch (_e) {
    return false;
  }
}

function openExternalSafe(shell, url) {
  if (!isSafeExternal(url)) {
    console.warn('[neo] refused to open external URL with scheme:', String(url).split(':')[0]);
    return false;
  }
  shell.openExternal(url);
  return true;
}

// The "Which Neo?" window's help link. Main opens this constant, so the page
// never chooses the address, and the window itself stays on its own file.
const SETUP_HELP_URL = 'https://yourneo.ai/docs/self-host/';

function openSetupHelp(shell) {
  return openExternalSafe(shell, SETUP_HELP_URL);
}

// The window has nowhere to go: no new windows, no navigation. A middle-click
// or Ctrl-click on the help link skips the page's click handler and lands here,
// so that one address still opens in the system browser.
function lockToOwnPage(webContents, shell) {
  const out = (url) => { if (url === SETUP_HELP_URL) openSetupHelp(shell); };
  webContents.setWindowOpenHandler(({ url }) => {
    out(url);
    return { action: 'deny' };
  });
  webContents.on('will-navigate', (event, url) => {
    event.preventDefault();
    out(url);
  });
}

module.exports = { SETUP_HELP_URL, openSetupHelp, lockToOwnPage, isSafeExternal, openExternalSafe, SAFE_SCHEMES };
