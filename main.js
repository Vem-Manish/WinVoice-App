// main.js  — WinVoice Electron shell v2 (fully fixed)
'use strict';

const { app, BrowserWindow, Tray, Menu, globalShortcut, ipcMain, nativeImage, shell } = require('electron');
const { spawn, exec, execSync, execFile } = require('child_process');
const path  = require('path');
const http  = require('http');
const net   = require('net');
const fs    = require('fs');
const os    = require('os');
const setupManager = require('./setup_manager');

// Prevent duplicate WinVoice instances fighting over the local backend port
const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (win) {
      if (!win.isVisible()) setPopupMode();
      else win.focus();
    }
  });
}

// ── Transparency flags — MUST come before any GPU/rendering flags ───────────
// These ensure Electron/Chromium properly composites the window with real alpha
// so that border-radius corners are transparent (show desktop) not dark-filled.
app.commandLine.appendSwitch('enable-transparent-visuals');
app.commandLine.appendSwitch('force-color-profile', 'srgb');

// ── Performance flags ─────────────────────────────────────────────────────
app.commandLine.appendSwitch('enable-begin-frame-scheduling');
app.commandLine.appendSwitch('enable-accelerated-2d-canvas');
app.commandLine.appendSwitch('enable-zero-copy');

const APP_HOST = '127.0.0.1';
let APP_PORT = 47821;
const getAppUrl = () => `http://${APP_HOST}:${APP_PORT}/homepage`;

// Domains that must open in the real system browser (OAuth, external links)
const EXTERNAL_DOMAINS = [
  'accounts.google.com',
  'oauth2.googleapis.com',
  'accounts.spotify.com',
  'api.spotify.com',
  'mail.google.com',
  'docs.google.com',
  'drive.google.com',
  'calendar.google.com',
];

let win, tray, backendProcess, calWin;
let isPopup  = true;
let winReady = false;
let isQuitting = false;
let _backendStartedOnce = false;
let _backendRestartTimes = [];
let _backendLogStream = null;
let _popupGraceUntil = 0;
let _voiceActive = false;
let _wakeReq = null;
let _wakeReconnectTimer = null;
let _pendingWake = false;

function _logBackend(line) {
  try {
    if (!_backendLogStream) {
      const logDir = path.join(process.env.APPDATA || app.getPath('userData'), 'WinVoice');
      fs.mkdirSync(logDir, { recursive: true });
      const logPath = path.join(logDir, 'backend.log');
      _backendLogStream = fs.createWriteStream(logPath, { flags: 'w' });
    }
    _backendLogStream.write(line);
  } catch (_) {}
}

const POPUP_W = 400,  POPUP_H = 580;
const FULL_W  = 1280, FULL_H  = 820;

// ─────────────────────────────────────────────────────────────────────────────
// 0. Tray icon — auto-generate if missing
// ─────────────────────────────────────────────────────────────────────────────
function ensureIcon() {
  const icoAsset = path.join(__dirname, 'assets', 'logo.ico');
  if (fs.existsSync(icoAsset)) return icoAsset;
  const iconPath = path.join(__dirname, 'static', 'favicon.ico');
  if (fs.existsSync(iconPath)) return iconPath;

  const staticDir = path.join(__dirname, 'static');
  if (!fs.existsSync(staticDir)) fs.mkdirSync(staticDir, { recursive: true });

  const pyScript = String.raw`
import struct,zlib,os,sys
def make(p):
    W=H=32;bg=(13,13,18,255);g=(242,170,92,255)
    px=[]
    for y in range(H):
        row=[]
        for x in range(W):
            nx=x/(W-1);ny=y/(H-1);iw=False
            if 0.07<=nx<=0.32 and 0.12<=ny<=0.90:
                if abs(nx-(0.07+ny*0.26))<0.06:iw=True
            if 0.68<=nx<=0.93 and 0.12<=ny<=0.90:
                if abs(nx-(0.93-ny*0.26))<0.06:iw=True
            if 0.30<=nx<=0.55 and 0.12<=ny<=0.90:
                if abs(nx-(0.68-ny*0.26))<0.055:iw=True
            if 0.45<=nx<=0.70 and 0.12<=ny<=0.90:
                if abs(nx-(0.32+ny*0.26))<0.055:iw=True
            row.append(g if iw else bg)
        px.append(row)
    def ck(t,d):
        c=zlib.crc32(t+d)&0xffffffff
        return struct.pack('>I',len(d))+t+d+struct.pack('>I',c)
    ih=struct.pack('>IIBBBBB',W,H,8,6,0,0,0)
    raw=b''.join(b'\x00'+bytes([c for px2 in r for c in px2]) for r in px)
    png=b'\x89PNG\r\n\x1a\n'+ck(b'IHDR',ih)+ck(b'IDAT',zlib.compress(raw,9))+ck(b'IEND',b'')
    ico=struct.pack('<HHH',0,1,1)+struct.pack('<BBBBHHII',0,0,0,0,1,32,len(png),22)+png
    os.makedirs(os.path.dirname(os.path.abspath(p)),exist_ok=True)
    open(p,'wb').write(ico)
make(sys.argv[1])
`;
  const tmpPy = path.join(os.tmpdir(), 'wv_icon.py');
  fs.writeFileSync(tmpPy, pyScript);

  const pythons = [
    path.join(__dirname, '.venv', 'Scripts', 'python.exe'),
    'python', 'python3',
  ];
  for (const py of pythons) {
    try {
      execSync(`"${py}" "${tmpPy}" "${iconPath}"`, { timeout: 8000, stdio: 'ignore', windowsHide: true });
      if (fs.existsSync(iconPath)) { console.log('[Icon] Created:', iconPath); return iconPath; }
    } catch (_) {}
  }
  console.warn('[Icon] Could not auto-generate icon');
  return null;
}

// ─────────────────────────────────────────────────────────────────────────────
// 1. Clean stale WinVoice backend processes & choose a conflict-free port
// ─────────────────────────────────────────────────────────────────────────────
function _canListen(port, host) {
  return new Promise((resolve) => {
    const srv = net.createServer();
    srv.once('error', () => resolve(false));
    srv.once('listening', () => {
      srv.close(() => resolve(true));
    });
    try {
      srv.listen({ port, host, exclusive: true });
    } catch (_) {
      resolve(false);
    }
  });
}

async function _isPortFree(port) {
  if (process.platform === 'win32') {
    try {
      const out = execSync(
        `netstat -ano | findstr ":${port} " | findstr "LISTENING"`,
        { timeout: 3000, stdio: ['pipe', 'pipe', 'ignore'], windowsHide: true }
      ).toString().trim();
      if (out) return false;
    } catch (_) {
      // findstr exits 1 when no matching line -> port not in netstat LISTENING
    }
  }
  const [freeAny, freeLoop] = await Promise.all([
    _canListen(port, '0.0.0.0'),
    _canListen(port, APP_HOST),
  ]);
  return freeAny && freeLoop;
}

async function resolveAppPort() {
  if (process.platform === 'win32') {
    // Only stop orphaned winvoice_server.exe processes; never kill unrelated user servers
    try {
      execSync('taskkill /IM winvoice_server.exe /F', { timeout: 3000, stdio: 'ignore', windowsHide: true });
      await new Promise((r) => setTimeout(r, 400));
    } catch (_) {}
  }

  for (let port = 47821; port <= 47850; port++) {
    if (await _isPortFree(port)) {
      if (port !== 47821) {
        console.warn(`[Boot] Port 47821 is occupied by another app — using port ${port} for WinVoice.`);
      }
      APP_PORT = port;
      return port;
    }
  }
  APP_PORT = 47821;
  return APP_PORT;
}

// ─────────────────────────────────────────────────────────────────────────────
// 2. Start Python (FastAPI) backend (Ollama handled by setup_manager.js)
// ─────────────────────────────────────────────────────────────────────────────
function _checkBackendUp() {
  return new Promise((resolve) => {
    const req = http.get(
      { host: APP_HOST, port: APP_PORT, path: '/healthz', timeout: 1500 },
      (res) => {
        let body = '';
        res.on('data', (c) => { body += c; });
        res.on('end', () => {
          if (res.statusCode !== 200) return resolve(false);
          try {
            const parsed = JSON.parse(body);
            resolve(parsed && parsed.app === 'WinVoice');
          } catch (_) {
            resolve(false);
          }
        });
      }
    );
    req.on('timeout', () => { req.destroy(); resolve(false); });
    req.on('error', () => resolve(false));
  });
}

function startBackend() {
  if (backendProcess && !backendProcess.killed && backendProcess.exitCode === null) {
    return backendProcess;
  }
  let pyExe = 'python';
  let args = ['main.py'];
  let cwd = __dirname;

  if (app.isPackaged) {
    const onedirExe = path.join(process.resourcesPath, 'winvoice_server', 'winvoice_server.exe');
    const legacyExe = path.join(process.resourcesPath, 'winvoice_server.exe');
    pyExe = fs.existsSync(onedirExe) ? onedirExe : legacyExe;
    args = [];
    cwd = path.dirname(pyExe);
    console.log('[Boot] Using packaged backend:', pyExe);
  } else {
    const venvPy = path.join(__dirname, '.venv', 'Scripts', 'python.exe');
    if (fs.existsSync(venvPy)) {
      pyExe = venvPy;
      console.log('[Boot] Using venv Python:', venvPy);
    } else {
      console.log('[Boot] Using global Python');
    }
  }

  const startedHidden = process.argv.includes('--hidden');
  backendProcess = spawn(pyExe, args, {
    cwd: cwd,
    windowsHide: true,
    shell: false,
    env: {
      ...process.env,
      PYTHONIOENCODING: 'utf-8',
      PYTHONUTF8: '1',
      PYTHONUNBUFFERED: '1',
      WINVOICE_HIDDEN: startedHidden ? '1' : '0',
      WINVOICE_HOST: APP_HOST,
      WINVOICE_PORT: String(APP_PORT),
    },
  });

  backendProcess._lastErr = '';
  backendProcess.stdout.on('data', d => {
    const s = d.toString();
    process.stdout.write(`[FastAPI] ${s}`);
    _logBackend(`[OUT] ${s}`);
  });
  backendProcess.stderr.on('data', d => {
    const s = d.toString();
    process.stderr.write(`[FastAPI ERR] ${s}`);
    _logBackend(`[ERR] ${s}`);
    backendProcess._lastErr = (backendProcess._lastErr + s).slice(-1500);
  });
  backendProcess.on('exit', code => {
    console.log(`[FastAPI] exited with code ${code}`);
    _logBackend(`[EXIT] code=${code} at ${new Date().toISOString()}\n`);
    if (isQuitting || !_backendStartedOnce) return;
    const now = Date.now();
    _backendRestartTimes = _backendRestartTimes.filter(t => now - t < 60000);
    if (_backendRestartTimes.length < 5) {
      _backendRestartTimes.push(now);
      console.warn('[FastAPI] Backend stopped unexpectedly — auto-restarting in 1.5s...');
      setTimeout(async () => {
        if (isQuitting) return;
        if (!(await _checkBackendUp())) {
          startBackend();
        }
      }, 1500);
    }
  });
  return backendProcess;
}

async function startBackendAndWait(timeoutMs = 45000) {
  const proc = startBackend();
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (proc.exitCode !== null && proc.exitCode !== 0) {
      const tail = (proc._lastErr || '').trim().split(/\r?\n/).slice(-3).join(' | ');
      throw new Error(`WinVoice backend failed to start (code ${proc.exitCode})${tail ? ': ' + tail : ''}`);
    }
    if (await _checkBackendUp()) {
      _backendStartedOnce = true;
      return true;
    }
    await new Promise(r => setTimeout(r, 400));
  }
  throw new Error(`WinVoice backend timed out starting on port ${APP_PORT}.`);
}

// ─────────────────────────────────────────────────────────────────────────────
// 4. BrowserWindow — with OAuth interception
// ─────────────────────────────────────────────────────────────────────────────
function createWindow() {
  win = new BrowserWindow({
    icon: ensureIcon(),
    width:  POPUP_W,
    height: POPUP_H,
    show:   false,
    frame:  false,
    // ── Transparency + rounded corners ──────────────────────────────
    // transparent:true + backgroundColor:'#00000000' tells Electron/Chromium
    // to composite the window with a transparent background.
    // The CSS on #app-root then draws the dark background with border-radius,
    // so the OS sees actual transparent pixels at the corners → rounded shell.
    transparent:     true,
    backgroundColor: '#00000000',
    roundedCorners:  true,    // Windows 11 DWM rounded corners (extra safety)
    hasShadow:       true,    // OS shadow under the rounded window
    alwaysOnTop:     true,
    skipTaskbar:     true,
    resizable:       true,
    titleBarStyle:   'hidden',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation:     true,
      backgroundThrottling: true,
      nodeIntegration:      false,
      // Needed so Chromium doesn't paint a white/black background behind the page
      offscreen: false,
    },
  });

  const _emitVisibility = (visible) => {
    if (win && winReady && !win.isDestroyed()) {
      win.webContents.send('window:visibility', visible);
    }
  };
  win.on('show',     () => _emitVisibility(true));
  win.on('restore',  () => _emitVisibility(true));
  win.on('hide',     () => _emitVisibility(false));
  win.on('minimize', () => _emitVisibility(false));

  // ── Intercept ALL navigation — send external URLs to system browser ──
  // This is the key fix for Google OAuth: instead of loading inside Electron,
  // accounts.google.com opens in Chrome/Edge/default browser.
  win.webContents.on('will-navigate', (event, url) => {
    if (isExternalUrl(url)) {
      event.preventDefault();
      console.log('[Nav] Opening externally:', url);
      shell.openExternal(url);
    }
  });

  // Same for any new-window requests (target="_blank", window.open, etc.)
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (isExternalUrl(url)) {
      shell.openExternal(url);
      return { action: 'deny' };
    }
    return { action: 'allow' };
  });

  // Wait for verified WinVoice /healthz before loading UI (never connect to a foreign app on :8000)
  async function loadWithRetry(attempts = 0) {
    const ok = await _checkBackendUp();
    if (!win || win.isDestroyed()) return;
    if (ok) {
      win.loadURL(getAppUrl()).catch(() => {
        if (attempts < 75) setTimeout(() => loadWithRetry(attempts + 1), 600);
      });
      return;
    }
    if (attempts >= 75) {
      win.loadURL(`data:text/html,<body style="background:#0d0d12;color:#f4f4f6;font-family:Segoe UI,sans-serif;padding:24px;"><h2>WinVoice could not connect to the backend.</h2><p>Please restart the app or check port ${APP_PORT}.</p></body>`);
      return;
    }
    setTimeout(() => loadWithRetry(attempts + 1), 600);
  }
  loadWithRetry();

  win.webContents.on('did-finish-load', () => {
    winReady = true;
    // Re-assert transparency after page load — Windows DWM sometimes needs this
    try { win.setBackgroundColor('#00000000'); } catch (_) {}
    if (!process.argv.includes('--hidden')) {
      win.show();
    }
    setTimeout(() => {
      if (!win) return;
      win.webContents.send('mode:change', isPopup ? 'popup' : 'full');
      if (_pendingWake) {
        _pendingWake = false;
        setPopupMode();
        setTimeout(() => { if (win) win.webContents.send('wake:trigger'); }, 180);
      }
    }, 200);
  });

  // Auto-hide when popup loses focus (never hide while listening/speaking after wake word)
  win.on('blur', () => {
    if (_voiceActive || Date.now() < _popupGraceUntil) return;
    if (isPopup && win && win.isVisible()) {
      setTimeout(() => {
        if (_voiceActive || Date.now() < _popupGraceUntil) return;
        if (isPopup && win && !win.isFocused()) win.hide();
      }, 180);
    }
  });

  // BUG-10: removed setPopupMode() call on close to prevent window flicker
  win.on('close', (e) => {
    if (!isQuitting) {
      e.preventDefault();
      isPopup = true;
      win.hide();
    }
  });

  win.on('closed', () => { win = null; });
}

function isExternalUrl(url) {
  try {
    const host = new URL(url).hostname.toLowerCase();
    // Keep local app URLs inside Electron
    if (host === APP_HOST || host === 'localhost') return false;
    // Send everything else (OAuth, Google Drive, mail, etc.) to system browser
    return true;
  } catch (_) {
    return false;
  }
}

// ─────────────────────────────────────────────────────────────────────────────
// 5. Wake-word SSE listener
// ─────────────────────────────────────────────────────────────────────────────
function _scheduleWakeReconnect(delayMs = 1500) {
  if (isQuitting || _wakeReconnectTimer) return;
  _wakeReconnectTimer = setTimeout(() => {
    _wakeReconnectTimer = null;
    startWakeWordListener();
  }, delayMs);
}

function startWakeWordListener() {
  if (isQuitting) return;
  if (!win) { _scheduleWakeReconnect(1000); return; }

  if (_wakeReconnectTimer) {
    clearTimeout(_wakeReconnectTimer);
    _wakeReconnectTimer = null;
  }
  if (_wakeReq) {
    try { _wakeReq.destroy(); } catch (_) {}
    _wakeReq = null;
  }

  let closed = false;
  const onDisconnect = (delayMs) => {
    if (closed) return;
    closed = true;
    if (_wakeReq === req) _wakeReq = null;
    _scheduleWakeReconnect(delayMs);
  };

  const req = http.get(`http://${APP_HOST}:${APP_PORT}/wake/stream`, (res) => {
    if (res.statusCode && res.statusCode >= 400) {
      res.resume();
      onDisconnect(1500);
      return;
    }
    let buf = '';
    res.on('data', chunk => {
      buf += chunk.toString();
      const events = buf.split('\n\n');
      buf = events.pop() || '';
      for (const evt of events) {
        if (evt.includes('data: wake')) {
          console.log('[WakeWord] Triggered!');
          if (!win || win.isDestroyed()) return;
          if (!winReady) {
            _pendingWake = true;
            return;
          }
          // Raise popup over background apps even if window was open behind Chrome or minimized
          if (!isPopup && win.isVisible() && win.isFocused()) {
            win.focus();
          } else {
            setPopupMode();
          }
          setTimeout(() => { if (win && !win.isDestroyed()) win.webContents.send('wake:trigger'); }, 180);
        }
      }
      if (buf.length > 512) buf = buf.slice(-256);
    });
    res.on('end', () => onDisconnect(1500));
    res.on('close', () => onDisconnect(1500));
    res.on('error', () => onDisconnect(1500));
  });

  _wakeReq = req;
  req.on('error', () => onDisconnect(1500));
}

// ─────────────────────────────────────────────────────────────────────────────
// 6. Mode helpers
// ─────────────────────────────────────────────────────────────────────────────
function setPopupMode() {
  if (!win || win.isDestroyed()) return;
  isPopup = true;
  _popupGraceUntil = Date.now() + 1800;
  win.setAlwaysOnTop(true, 'pop-up-menu');
  win.setSkipTaskbar(true);

  if (win.isMinimized()) {
    win.restore();
  }
  if (win.isMaximized()) {
    win.unmaximize();
  }

  // Enforce size and center just in case
  win.setSize(POPUP_W, POPUP_H, false);
  win.center();

  try { win.setBackgroundColor('#00000000'); } catch (_) {}
  if (!win.isVisible()) {
    win.show();
  }
  try { win.moveTop(); } catch (_) {}
  if (process.platform === 'win32') {
    try { app.focus({ steal: true }); } catch (_) {}
  }
  win.focus();

  if (winReady) win.webContents.send('mode:change', 'popup');
  _triggerBackendWarmup();
  updateTrayMenu();
}

function setFullMode() {
  if (!win) return;
  isPopup = false;
  win.setAlwaysOnTop(false);
  win.setSkipTaskbar(false);
  win.setResizable(true);
  
  try { win.setBackgroundColor('#0d0d12'); } catch (_) {}
  
  win.maximize();
  win.show();
  win.focus();
  
  if (winReady) win.webContents.send('mode:change', 'full');
  _triggerBackendWarmup();
  updateTrayMenu();
}

function toggleMode() { if (isPopup) setFullMode(); else setPopupMode(); }

// ─────────────────────────────────────────────────────────────────────────────
// 7. Tray
// ─────────────────────────────────────────────────────────────────────────────
function updateTrayMenu() {
  if (!tray) return;
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: isPopup ? '✅ Popup Mode'        : 'Show Popup',           click: setPopupMode },
    { label: isPopup ? 'Open Full Dashboard' : '✅ Full Dashboard',     click: setFullMode  },
    { type: 'separator' },
    { label: 'Toggle Popup / Full',                                      click: toggleMode   },
    { type: 'separator' },
    { label: 'Reload UI', click: () => { if (win) win.webContents.reload(); } },
    { type: 'separator' },
    { label: 'Quit WinVoice', click: quitAll },
  ]));
}

function createTray() {
  const iconPath = ensureIcon();
  try {
    tray = iconPath ? new Tray(iconPath) : new Tray(nativeImage.createEmpty());
  } catch (e) {
    console.error('[Tray] Create failed:', e.message);
    try { tray = new Tray(nativeImage.createEmpty()); } catch (_) { return; }
  }
  tray.setToolTip('WinVoice AI Assistant');
  tray.on('click', () => {
    if (!win) return;
    if (win.isVisible() && win.isFocused()) win.hide(); else setPopupMode();
  });
  tray.on('double-click', setFullMode);
  updateTrayMenu();
  console.log('[Tray] System tray ready');
}

// ─────────────────────────────────────────────────────────────────────────────
// 8. IPC
// ─────────────────────────────────────────────────────────────────────────────
// SEC-1: HTML sanitizer to prevent XSS/RCE via notification content
function escapeHtml(str) {
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#x27;');
}

// BUG-06: track shown notification IDs to prevent re-displaying
const _shownNotifIds = new Set();

function _triggerBackendWarmup() {
  try {
    const req = http.request(
      { host: APP_HOST, port: APP_PORT, path: '/ai/warmup', method: 'POST', timeout: 1000 },
      (res) => { res.resume(); }
    );
    req.on('error', () => {});
    req.end();
  } catch (_) {}
}

function _showNotificationPopup(n) {
  if (_shownNotifIds.has(n.id)) return;
  _shownNotifIds.add(n.id);

  const { screen } = require('electron');
  const { width, height } = screen.getPrimaryDisplay().workAreaSize;
  const popup = new BrowserWindow({
    icon: ensureIcon(),
    width: 380, height: 130,
    x: width - 380 - 24, y: height - 130 - 24,
    frame: false, transparent: true, alwaysOnTop: true, skipTaskbar: true,
    webPreferences: { nodeIntegration: false, contextIsolation: true }
  });

  popup.on('closed', () => { popup.destroy?.(); });

  const safeTitle   = escapeHtml(n.title);
  const safeMessage = escapeHtml(n.message).replace(/\n/g, '<br>');

  const html = `
  <html><body style="margin:0; padding:16px; font-family:'Segoe UI',sans-serif; background:rgba(15,18,25,0.7); backdrop-filter:blur(20px); border-radius:16px; border:1px solid rgba(255,255,255,0.1); color:white; overflow:hidden; display:flex; flex-direction:column; box-shadow:0 10px 30px rgba(0,0,0,0.5);">
    <div style="width:4px; height:100%; background:#eab308; position:absolute; left:0; top:0;"></div>
    <div style="font-weight:bold; font-size:14px; margin-left:12px; color:#e4e4e7; letter-spacing:1px">⏰ ${safeTitle.toUpperCase()}</div>
    <div style="margin-top:10px; margin-left:12px; font-size:15px; color:#a1a1aa; line-height:1.4">${safeMessage}</div>
    <div style="flex:1"></div>
    <div style="text-align:right;">
        <button onclick="window.close()" style="background:rgba(255,255,255,0.1); border:none; color:white; padding:6px 16px; border-radius:8px; cursor:pointer; font-weight:bold; font-size:13px; transition:0.2s" onmouseover="this.style.background='rgba(255,255,255,0.2)'" onmouseout="this.style.background='rgba(255,255,255,0.1)'">Dismiss</button>
    </div>
    <script>setTimeout(()=>window.close(), 15000);</script>
  </body></html>
  `;
  popup.loadURL(`data:text/html;charset=utf-8,${encodeURIComponent(html)}`);
}

function startNotificationPolling() {
  if (isQuitting) return;
  const req = http.get(`http://${APP_HOST}:${APP_PORT}/notifications/stream`, (res) => {
    let buf = '';
    res.on('data', (chunk) => {
      buf += chunk.toString();
      const parts = buf.split('\n\n');
      buf = parts.pop() || '';
      for (const frame of parts) {
        const line = frame.split('\n').find(l => l.startsWith('data:'));
        if (!line) continue;
        try {
          const json = JSON.parse(line.slice(5).trim());
          if (json.notifications && json.notifications.length > 0) {
            json.notifications.forEach(_showNotificationPopup);
          }
        } catch (_) {}
      }
    });
    res.on('end', () => setTimeout(startNotificationPolling, 2500));
  });
  req.on('error', () => setTimeout(startNotificationPolling, 2500));
}

function openWhatsAppCalibrationWindow() {
  if (calWin && !calWin.isDestroyed()) {
    calWin.show();
    calWin.focus();
    return;
  }
  calWin = new BrowserWindow({
    icon: ensureIcon(),
    width: 440,
    height: 365,
    frame: false,
    transparent: true,
    backgroundColor: '#00000000',
    alwaysOnTop: true,
    resizable: false,
    center: true,
    show: false,
    webPreferences: {
      preload: path.join(__dirname, 'calibrate_preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  calWin.loadFile(path.join(__dirname, 'calibrate.html'));
  calWin.once('ready-to-show', () => {
    calWin.show();
    calWin.focus();
  });
  calWin.on('closed', () => { calWin = null; });
}

function registerIPC() {
  ipcMain.on('shell:popup',  () => setPopupMode());
  ipcMain.on('shell:full',   () => setFullMode());
  ipcMain.on('shell:hide',   () => { if (win) win.hide(); });
  ipcMain.on('win:minimize', () => { if (win) win.minimize(); });
  ipcMain.on('voice:state',  (_event, active) => { _voiceActive = !!active; });
  // Open any URL in the system browser (used for OAuth)
  ipcMain.on('open:external', (_event, url) => {
    console.log('[IPC] Opening externally:', url);
    shell.openExternal(url).catch(e => console.warn('[IPC] openExternal error:', e));
  });
  ipcMain.on('whatsapp:calibrate', () => openWhatsAppCalibrationWindow());
  ipcMain.on('cal:close', () => { if (calWin && !calWin.isDestroyed()) calWin.close(); });
  ipcMain.handle('cal:capture', () => new Promise((resolve) => {
    const req = http.request(
      { host: APP_HOST, port: APP_PORT, path: '/auth/whatsapp/capture', method: 'POST', timeout: 5000 },
      (res) => {
        let body = '';
        res.on('data', c => body += c);
        res.on('end', () => {
          try { resolve(JSON.parse(body)); }
          catch (_) { resolve({ status: 'error', message: 'Invalid backend response' }); }
        });
      }
    );
    req.on('timeout', () => { req.destroy(); resolve({ status: 'error', message: 'Backend timed out' }); });
    req.on('error', err => resolve({ status: 'error', message: err.message }));
    req.end();
  }));
}

// ─────────────────────────────────────────────────────────────────────────────
// 9. Shutdown
// ─────────────────────────────────────────────────────────────────────────────
function quitAll() {
  isQuitting = true;
  console.log('[Shutdown] Quitting WinVoice.');
  globalShortcut.unregisterAll();
  try { http.get(`http://${APP_HOST}:${APP_PORT}/shutdown`, () => {}).on('error', () => {}); } catch (_) {}
  if (backendProcess && backendProcess.pid) {
    if (process.platform === 'win32') {
      exec(`taskkill /pid ${backendProcess.pid} /t /f`, { windowsHide: true }, () => {});
    } else {
      try { backendProcess.kill(); } catch (_) {}
    }
  }
  if (calWin && !calWin.isDestroyed()) { try { calWin.destroy(); } catch (_) {} }
  if (tray) { try { tray.destroy(); } catch (_) {} }
  app.exit(0);
}

// ─────────────────────────────────────────────────────────────────────────────
// 10. Boot sequence
// ─────────────────────────────────────────────────────────────────────────────
// STARTUP-1: boot sequence is now async so ensureOllama can be awaited
app.whenReady().then(async () => {
  // ── Step 1: Clean stale winvoice_server & choose conflict-free port ─
  console.log('[Boot] Resolving WinVoice backend port…');
  await resolveAppPort();
  console.log(`[Boot] Assigned backend port ${APP_PORT}`);

  // ── Step 2: Ensure Ollama & qwen2.5:7b + backend (show Setup UI if first run) ──
  console.log('[Boot] Running startup readiness check…');
  const check = await setupManager.quickCheckReady();
  if (check.ready) {
    console.log('[Boot] Ollama & required model already ready.');
    _backendStartedOnce = true;
    startBackend();
  } else {
    console.log('[Boot] First-time setup required — opening Setup Wizard…');
    const setupRes = await setupManager.runSetupWizard({
      app,
      iconPath: ensureIcon(),
      startBackendAndWait,
    });
    if (!setupRes || setupRes.cancelled) {
      quitAll();
      return;
    }
  }

  // ── Step 3: Create UI ───────────────────────────────────────────────
  createWindow();
  createTray();
  registerIPC();
  startNotificationPolling();

  // ── Step 5: Register global hotkeys ─────────────────────────────────
  // Try Ctrl+Space first; if taken, fall back to Ctrl+Shift+Space
  let hotkeyRegistered = false;
  const hotkeys = ['CommandOrControl+Space', 'CommandOrControl+Shift+Space', 'Alt+Space'];

  for (const hk of hotkeys) {
    const ok = globalShortcut.register(hk, () => {
      if (!win) return;
      if (win.isVisible() && win.isFocused()) {
        win.hide();
      } else {
        setPopupMode();
        setTimeout(() => { if (win) win.webContents.send('hotkey:trigger'); }, 150);
      }
    });
    if (ok) {
      console.log(`[Hotkey] Registered: ${hk}`);
      hotkeyRegistered = true;
      break;
    }
    console.warn(`[Hotkey] ${hk} taken, trying next…`);
  }

  if (!hotkeyRegistered) {
    console.warn('[Hotkey] All hotkeys taken — use tray to open WinVoice');
  }

  // ── Step 6: Start wake-word SSE listener right away (auto-retries until backend ready) ──
  setTimeout(startWakeWordListener, 1000);

  // ── Step 7: Auto-start with Windows ────────────────────────────────
  if (app.isPackaged) {
    app.setLoginItemSettings({
      openAtLogin: true,
      args: ['--hidden']
    });
  }
});

app.on('will-quit', () => globalShortcut.unregisterAll());
app.on('window-all-closed', (e) => e.preventDefault());
app.on('activate', () => { if (!win) createWindow(); else setPopupMode(); });