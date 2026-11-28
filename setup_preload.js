// setup_preload.js — Secure IPC bridge for WinVoice First-Run Setup Window
'use strict';
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('setupAPI', {
  onState: (cb) => {
    ipcRenderer.removeAllListeners('setup:state');
    ipcRenderer.on('setup:state', (_e, payload) => cb(payload));
  },
  retry: () => ipcRenderer.send('setup:retry'),
  skip:  () => ipcRenderer.send('setup:skip'),
  quit:  () => ipcRenderer.send('setup:quit'),
});
