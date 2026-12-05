// calibrate_preload.js — IPC bridge for WinVoice WhatsApp Calibration Window
'use strict';
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('calAPI', {
  capture: () => ipcRenderer.invoke('cal:capture'),
  close:   () => ipcRenderer.send('cal:close'),
});
