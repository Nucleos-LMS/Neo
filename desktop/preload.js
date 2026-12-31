'use strict';
// Preload for the Settings window. Exposes a NARROW, audited bridge to the
// renderer — no direct Node/fs access from the page. The secret only ever
// travels renderer -> main (to be saved); it is never sent back to the page.
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('echo', {
  getConfig: () => ipcRenderer.invoke('config:get'),
  saveConfig: (patch) => ipcRenderer.invoke('config:save', patch),
  toggleBridge: () => ipcRenderer.invoke('bridge:toggle'),
  getStatus: () => ipcRenderer.invoke('bridge:status'),
  updateStatus: () => ipcRenderer.invoke('update:status'),
  updateCheck: () => ipcRenderer.invoke('update:check'),
  updateInstall: () => ipcRenderer.invoke('update:install'),
  thisDevice: () => ipcRenderer.invoke('device:this'),
  onStatus: (cb) => {
    const h = (_e, s) => cb(s);
    ipcRenderer.on('bridge-status', h);
    return () => ipcRenderer.removeListener('bridge-status', h);
  },
  onLog: (cb) => {
    const h = (_e, line) => cb(line);
    ipcRenderer.on('bridge-log', h);
    return () => ipcRenderer.removeListener('bridge-log', h);
  }
});
