'use strict';
// Preload for the "Which Neo?" window (first launch with no server). Two
// calls: hand the typed address to main, which validates it and connects; and
// open the setup guide, which takes no address from the page.
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('neoWhich', {
  connect: (address) => ipcRenderer.invoke('which:connect', String(address || '')),
  setupHelp: () => ipcRenderer.invoke('which:setup-help')
});
