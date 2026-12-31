'use strict';
// The commands behind Neo's own small windows (Settings, Which Neo?, Older
// copies) can change the server, hold the connection open and install updates.
// Only the page that window itself loaded may call them: not the main window,
// which shows a website, and not a frame inside.
function fromWindow(getWindow, fn) {
  return (evt, ...args) => {
    const win = getWindow();
    const wc = win && !win.isDestroyed() ? win.webContents : null;
    if (!wc || evt.sender !== wc || evt.senderFrame !== wc.mainFrame) {
      throw new Error('Not allowed from this window.');
    }
    return fn(evt, ...args);
  };
}

// A window like that shows only the page it was opened with. A link or a script
// in it can not turn it into a website that then has those commands.
function stayOnOwnPage(win) {
  win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  for (const event of ['will-navigate', 'will-frame-navigate', 'will-redirect']) {
    win.webContents.on(event, (e) => e.preventDefault());
  }
}

module.exports = { fromWindow, stayOnOwnPage };
