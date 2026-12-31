'use strict';
// Preload for the MAIN window (the Neo web app, remote content, sandboxed).
// ONE read-only call: which paired device this window is running on. The
// "Finish setting up Neo" card needs it: a neo:// Grant link opens Neo on the
// computer you click it on, so with two Macs paired the card must know which
// one THIS is before it offers Grant. No config, no secret, no
// Node: main answers only for a page on this app's own server.
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('echo', {
  thisDevice: () => ipcRenderer.invoke('device:this')
});
