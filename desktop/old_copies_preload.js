'use strict';
// Preload for the "Other copies of Neo found" window (old_copies.html). The
// renderer only ever sends item IDS back; main holds the detected paths.
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('neoOldCopies', {
  list: () => ipcRenderer.invoke('oldcopies:list'),
  remove: (ids, dontAsk) => ipcRenderer.invoke('oldcopies:remove',
    Array.isArray(ids) ? ids.map(String) : [], !!dontAsk),
  notNow: (dontAsk) => ipcRenderer.invoke('oldcopies:notnow', !!dontAsk),
  reveal: (id) => ipcRenderer.invoke('oldcopies:reveal', String(id || ''))
});
