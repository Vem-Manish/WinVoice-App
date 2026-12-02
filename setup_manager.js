// setup_manager.js — Automated first-run setup & verification for Ollama, qwen2.5:7b, and WinVoice core
'use strict';

const { BrowserWindow, ipcMain, powerSaveBlocker } = require('electron');
const { spawn } = require('child_process');
const path  = require('path');
const http  = require('http');
const https = require('https');
const fs    = require('fs');
const os    = require('os');

const OLLAMA_DOWNLOAD_URL = 'https://ollama.com/download/OllamaSetup.exe';
const OLLAMA_HOST         = '127.0.0.1';
const OLLAMA_PORT         = 11434;
const REQUIRED_MODEL      = 'qwen2.5:7b';

function formatBytes(bytes) {
  if (!bytes || bytes <= 0) return '0 MB';
  const gb = bytes / (1024 * 1024 * 1024);
  if (gb >= 1) return `${gb.toFixed(2)} GB`;
  return `${(bytes / (1024 * 1024)).toFixed(0)} MB`;
}

function fetchOllamaTags(timeoutMs = 2500) {
  return new Promise((resolve) => {
    const req = http.get(
      { host: OLLAMA_HOST, port: OLLAMA_PORT, path: '/api/tags', timeout: timeoutMs },
      (res) => {
        let body = '';
        res.on('data', (c) => { body += c; });
        res.on('end', () => {
          if (res.statusCode !== 200) return resolve({ up: false, models: [] });
          try {
            const parsed = JSON.parse(body);
            resolve({ up: true, models: Array.isArray(parsed.models) ? parsed.models : [] });
          } catch (_) {
            resolve({ up: true, models: [] });
          }
        });
      }
    );
    req.on('timeout', () => { req.destroy(); resolve({ up: false, models: [] }); });
    req.on('error', () => resolve({ up: false, models: [] }));
  });
}

function hasRequiredModel(models, required = REQUIRED_MODEL) {
  const target = required.toLowerCase();
  return (models || []).some((m) => {
    const name = String(m.name || m.model || '').toLowerCase();
    return name === target || name === `${target}:latest` || name.startsWith(`${target}-`);
  });
}

function findOllama() {
  const candidates = [
    path.join(process.env.LOCALAPPDATA || '', 'Programs', 'Ollama', 'ollama.exe'),
    path.join(process.env.ProgramFiles || 'C:\\Program Files', 'Ollama', 'ollama.exe'),
    path.join('C:\\', 'Program Files', 'Ollama', 'ollama.exe'),
    path.join(process.env['ProgramFiles(x86)'] || '', 'Ollama', 'ollama.exe'),
    path.join(process.env.USERPROFILE || '', 'AppData', 'Local', 'Programs', 'Ollama', 'ollama.exe'),
  ];
  for (const c of candidates) {
    if (c && fs.existsSync(c)) return c;
  }
  const pathDirs = (process.env.PATH || '').split(path.delimiter).filter(Boolean);
  for (const dir of pathDirs) {
    const exe = path.join(dir, 'ollama.exe');
    try {
      if (fs.existsSync(exe)) return exe;
    } catch (_) {}
  }
  return null;
}

function formatPullStatus(rawStatus, modelName) {
  const s = String(rawStatus || '').trim().toLowerCase();
  if (!s) return `Downloading ${modelName}`;
  if (s.startsWith('resuming ')) return `Resuming ${modelName}…`;
  if (s.startsWith('reconnecting')) return String(rawStatus);
  if (s.startsWith('pulling manifest')) return `Preparing ${modelName}…`;
  if (s.startsWith('pulling ')) return `Downloading ${modelName}`;
  if (s.startsWith('verifying')) return `Verifying ${modelName}…`;
  if (s.startsWith('writing')) return `Saving ${modelName}…`;
  if (s === 'success') return `${modelName} ready`;
  return `${modelName} (${rawStatus})`;
}

function findBundledOllamaSetup(app) {
  const candidates = [
    app.isPackaged ? path.join(process.resourcesPath, 'OllamaSetup.exe') : path.join(__dirname, 'OllamaSetup.exe'),
    path.join(path.dirname(app.getPath('exe')), 'OllamaSetup.exe'),
  ];
  for (const c of candidates) {
    try {
      if (fs.existsSync(c) && fs.statSync(c).size > 50 * 1024 * 1024) {
        return c;
      }
    } catch (_) {}
  }
  return null;
}

function downloadFileWithProgress(urlStr, destPath, onProgress, redirectsLeft = 10) {
  return new Promise((resolve, reject) => {
    let parsed;
    try {
      parsed = new URL(urlStr);
    } catch (e) {
      return reject(new Error(`Invalid download URL: ${urlStr}`));
    }
    const client = parsed.protocol === 'http:' ? http : https;
    const req = client.get(
      urlStr,
      { headers: { 'User-Agent': 'WinVoice-Setup/1.0' }, timeout: 30000 },
      (res) => {
        if ([301, 302, 303, 307, 308].includes(res.statusCode) && res.headers.location) {
          res.resume();
          if (redirectsLeft <= 0) return reject(new Error('Too many redirects downloading OllamaSetup.exe'));
          const nextUrl = new URL(res.headers.location, urlStr).toString();
          return downloadFileWithProgress(nextUrl, destPath, onProgress, redirectsLeft - 1)
            .then(resolve, reject);
        }
        if (res.statusCode !== 200) {
          res.resume();
          return reject(new Error(`Download failed with HTTP ${res.statusCode}`));
        }

        const total = parseInt(res.headers['content-length'] || '0', 10) || 0;
        const partPath = `${destPath}.part`;
        try { if (fs.existsSync(partPath)) fs.unlinkSync(partPath); } catch (_) {}
        const out = fs.createWriteStream(partPath);
        let received = 0;
        let lastEmit = 0;

        res.on('data', (chunk) => {
          received += chunk.length;
          const now = Date.now();
          if (now - lastEmit >= 150) {
            lastEmit = now;
            const pct = total > 0 ? Math.min(99, Math.round((received / total) * 100)) : null;
            onProgress(received, total, pct);
          }
        });

        res.pipe(out);

        const cleanupPart = () => {
          try { if (fs.existsSync(partPath)) fs.unlinkSync(partPath); } catch (_) {}
        };

        out.on('finish', () => {
          out.close(() => {
            if (received < 50 * 1024 * 1024) {
              cleanupPart();
              return reject(new Error(`Downloaded installer appears incomplete (${formatBytes(received)}).`));
            }
            try {
              if (fs.existsSync(destPath)) fs.unlinkSync(destPath);
              fs.renameSync(partPath, destPath);
              onProgress(received, total || received, 100);
              resolve(destPath);
            } catch (err) {
              cleanupPart();
              reject(err);
            }
          });
        });

        res.on('error', (err) => { out.destroy(); cleanupPart(); reject(err); });
        out.on('error', (err) => { res.destroy(); cleanupPart(); reject(err); });
      }
    );
    req.on('timeout', () => { req.destroy(new Error('Download timed out — check your internet connection.')); });
    req.on('error', reject);
  });
}

function installOllamaSilently(setupExePath) {
  return new Promise((resolve, reject) => {
    const child = spawn(
      setupExePath,
      ['/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/SP-'],
      { windowsHide: true, stdio: 'ignore', shell: false }
    );
    child.on('error', (err) => reject(new Error(`Failed to start OllamaSetup.exe: ${err.message}`)));
    child.on('exit', async (code) => {
      if (code !== 0) {
        return reject(new Error(`OllamaSetup.exe exited with code ${code}`));
      }
      // Give Windows filesystem / antivirus a moment to flush ollama.exe
      for (let i = 0; i < 30; i++) {
        const exe = findOllama();
        if (exe) return resolve(exe);
        await new Promise((r) => setTimeout(r, 400));
      }
      reject(new Error('Ollama installer finished, but ollama.exe could not be located.'));
    });
  });
}

async function startOllamaService(ollamaExe) {
  const firstCheck = await fetchOllamaTags(2000);
  if (firstCheck.up) return firstCheck;

  const proc = spawn(ollamaExe, ['serve'], {
    detached: true,
    stdio: 'ignore',
    windowsHide: true,
    shell: false,
    env: {
      ...process.env,
      OLLAMA_NOPRUNE: '1',
    },
  });
  proc.unref();

  const deadline = Date.now() + 25000;
  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 500));
    const status = await fetchOllamaTags(2000);
    if (status.up) return status;
  }
  throw new Error('Ollama service did not respond on port 11434 within 25 seconds.');
}

function pullOllamaOnce(modelName, layers, onProgress) {
  return new Promise((resolve, reject) => {
    const payload = JSON.stringify({ name: modelName, stream: true });
    let settled = false;
    let stallTimer = null;

    const finishErr = (err) => {
      if (settled) return;
      settled = true;
      if (stallTimer) clearTimeout(stallTimer);
      reject(err);
    };

    const req = http.request(
      {
        host: OLLAMA_HOST,
        port: OLLAMA_PORT,
        path: '/api/pull',
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Content-Length': Buffer.byteLength(payload),
        },
      },
      (res) => {
        if (res.statusCode !== 200) {
          res.resume();
          return finishErr(new Error(`Ollama pull failed with HTTP ${res.statusCode}`));
        }
        let remainder = '';
        let lastEmit = 0;

        const resetStall = () => {
          if (stallTimer) clearTimeout(stallTimer);
          stallTimer = setTimeout(() => {
            res.destroy();
            req.destroy();
            finishErr(new Error('Model download stalled (no data received for 90s).'));
          }, 90000);
        };
        resetStall();

        res.on('data', (chunk) => {
          resetStall();
          remainder += chunk.toString('utf8');
          const lines = remainder.split('\n');
          remainder = lines.pop() || '';

          for (const raw of lines) {
            const line = raw.trim();
            if (!line) continue;
            try {
              const msg = JSON.parse(line);
              if (msg.error) {
                res.destroy();
                return finishErr(new Error(`Model download error: ${msg.error}`));
              }

              let reSyncing = false;
              const digest = msg.digest ? String(msg.digest) : null;
              const msgTotal = Number(msg.total || 0);
              const msgComp = Number(msg.completed || 0);

              if (digest && msgTotal > 0) {
                const prev = layers.get(digest) || { total: msgTotal, completed: 0 };
                if (msgTotal > 100 * 1024 * 1024 && msgComp < prev.completed) {
                  reSyncing = true;
                }
                layers.set(digest, {
                  total: Math.max(prev.total, msgTotal),
                  completed: Math.min(Math.max(prev.total, msgTotal), Math.max(prev.completed, msgComp)),
                });
              }

              let aggTotal = 0;
              let aggComp = 0;
              for (const l of layers.values()) {
                aggTotal += l.total;
                aggComp += l.completed;
              }

              const now = Date.now();
              const isTerminalStatus = msg.status === 'success' || String(msg.status || '').startsWith('verifying') || String(msg.status || '').startsWith('writing');
              if (now - lastEmit >= 150 || isTerminalStatus) {
                lastEmit = now;
                let pct = null;
                if (msg.status === 'success') {
                  pct = 100;
                } else if (aggTotal > 0) {
                  pct = Math.min(99, Math.round((aggComp / aggTotal) * 100));
                }
                const displayStatus = reSyncing ? `Resuming ${modelName} chunk` : (msg.status || 'Downloading…');
                onProgress(displayStatus, aggComp, aggTotal, pct);
              }
            } catch (_) {}
          }
        });

        res.on('end', async () => {
          if (stallTimer) clearTimeout(stallTimer);
          if (settled) return;
          const check = await fetchOllamaTags(3000);
          if (check.up && hasRequiredModel(check.models, modelName)) {
            settled = true;
            return resolve(true);
          }
          finishErr(new Error(`Pull stream ended before ${modelName} finished installing.`));
        });

        res.on('error', (err) => finishErr(err));
      }
    );
    req.on('error', (err) => finishErr(new Error(`Cannot reach Ollama API to pull model: ${err.message}`)));
    req.write(payload);
    req.end();
  });
}

async function pullOllamaModel(modelName, onProgress) {
  const layers = new Map();
  const maxAttempts = 3;
  let lastErr = null;

  for (let attempt = 1; attempt <= maxAttempts; attempt++) {
    try {
      return await pullOllamaOnce(modelName, layers, onProgress);
    } catch (err) {
      lastErr = err;
      // Do not retry fatal disk-space or invalid-model errors
      const msg = String(err.message || '').toLowerCase();
      if (msg.includes('no space') || msg.includes('not found') || attempt === maxAttempts) {
        throw err;
      }
      onProgress(`Reconnecting (${attempt}/${maxAttempts - 1})…`, 0, 0, null);
      await new Promise((r) => setTimeout(r, 2500));
    }
  }
  throw lastErr || new Error(`Failed to download ${modelName}`);
}

async function quickCheckReady() {
  let tags = await fetchOllamaTags(1500);
  if (!tags.up) {
    const exe = findOllama();
    if (!exe) return { ready: false };
    try {
      tags = await startOllamaService(exe);
    } catch (_) {
      return { ready: false };
    }
  }
  return { ready: hasRequiredModel(tags.models, REQUIRED_MODEL) };
}

async function runSetupWizard({ app, iconPath, startBackendAndWait }) {
  return new Promise((resolve) => {
    const state = {
      steps: {
        ollama:  { state: 'pending', detail: 'Checking installation…' },
        service: { state: 'pending', detail: 'Waiting…' },
        model:   { state: 'pending', detail: 'Waiting…' },
        backend: { state: 'pending', detail: 'Waiting…' },
      },
      status: 'Preparing setup…',
      percent: 0,
      indeterminate: true,
      error: null,
    };

    const setupWin = new BrowserWindow({
      icon: iconPath || undefined,
      width: 460,
      height: 430,
      frame: false,
      transparent: true,
      backgroundColor: '#00000000',
      resizable: false,
      center: true,
      show: false,
      webPreferences: {
        preload: path.join(__dirname, 'setup_preload.js'),
        contextIsolation: true,
        nodeIntegration: false,
      },
    });

    let finished = false;
    let running = false;
    let lastHadError = false;
    let psbId = null;
    try { psbId = powerSaveBlocker.start('prevent-app-suspension'); } catch (_) {}

    const pushState = () => {
      if (!setupWin.isDestroyed() && setupWin.webContents) {
        const hasErr = Boolean(state.error);
        if (hasErr !== lastHadError) {
          lastHadError = hasErr;
          try { setupWin.setSize(460, hasErr ? 505 : 430); } catch (_) {}
        }
        setupWin.webContents.send('setup:state', state);
      }
    };

    const cleanupHandlers = () => {
      if (psbId !== null) {
        try { powerSaveBlocker.stop(psbId); } catch (_) {}
        psbId = null;
      }
      ipcMain.removeAllListeners('setup:retry');
      ipcMain.removeAllListeners('setup:skip');
      ipcMain.removeAllListeners('setup:quit');
    };

    const completeAndClose = (result) => {
      if (finished) return;
      finished = true;
      cleanupHandlers();
      if (!setupWin.isDestroyed()) setupWin.close();
      resolve(result);
    };

    async function executePipeline({ skipAI = false } = {}) {
      if (running || finished) return;
      running = true;
      state.error = null;
      pushState();

      try {
        if (!skipAI) {
          // ── Step 1: Ensure Ollama installed ────────────────────────────
          state.steps.ollama = { state: 'active', detail: 'Checking Ollama installation…' };
          state.status = 'Checking Ollama…';
          state.indeterminate = true;
          pushState();

          let ollamaExe = findOllama();
          if (!ollamaExe) {
            let setupPath = findBundledOllamaSetup(app);
            let downloadedTemp = false;

            if (!setupPath) {
              const tmpInstaller = path.join(os.tmpdir(), 'WinVoice_OllamaSetup.exe');
              state.steps.ollama = { state: 'active', detail: 'Downloading Ollama installer…' };
              state.status = 'Downloading Ollama…';
              state.indeterminate = false;
              state.percent = 0;
              pushState();

              setupPath = await downloadFileWithProgress(
                OLLAMA_DOWNLOAD_URL,
                tmpInstaller,
                (rec, total, pct) => {
                  state.percent = pct !== null ? pct : 0;
                  state.indeterminate = pct === null;
                  state.status = total > 0
                    ? `Downloading Ollama (${formatBytes(rec)} / ${formatBytes(total)})`
                    : `Downloading Ollama (${formatBytes(rec)})`;
                  state.steps.ollama.detail = state.status;
                  pushState();
                }
              );
              downloadedTemp = true;
            }

            state.steps.ollama = { state: 'active', detail: 'Installing Ollama silently…' };
            state.status = 'Installing Ollama (this may take a minute)…';
            state.indeterminate = true;
            pushState();

            ollamaExe = await installOllamaSilently(setupPath);
            if (downloadedTemp) {
              try { fs.unlinkSync(setupPath); } catch (_) {}
            }
          }
          state.steps.ollama = { state: 'done', detail: 'Ollama installed' };
          pushState();

          // ── Step 2: Start Ollama service ───────────────────────────────
          state.steps.service = { state: 'active', detail: 'Starting Ollama service…' };
          state.status = 'Starting Ollama engine…';
          state.indeterminate = true;
          pushState();

          const tags = await startOllamaService(ollamaExe);
          state.steps.service = { state: 'done', detail: 'Ollama running on port 11434' };
          pushState();

          // ── Step 3: Pull & verify qwen2.5:7b ──────────────────────────
          state.steps.model = { state: 'active', detail: `Checking ${REQUIRED_MODEL}…` };
          state.status = `Verifying ${REQUIRED_MODEL}…`;
          pushState();

          if (!hasRequiredModel(tags.models, REQUIRED_MODEL)) {
            await pullOllamaModel(REQUIRED_MODEL, (msgStatus, comp, total, pct) => {
              const label = formatPullStatus(msgStatus, REQUIRED_MODEL);
              state.indeterminate = pct === null;
              state.percent = pct !== null ? pct : 0;
              state.status = total > 0
                ? `${label} · ${formatBytes(comp)} / ${formatBytes(total)}`
                : label;
              state.steps.model.detail = state.status;
              pushState();
            });
          }
          state.steps.model = { state: 'done', detail: `${REQUIRED_MODEL} ready` };
          pushState();
        } else {
          state.steps.ollama  = { state: 'done', detail: 'Skipped (Fast Mode)' };
          state.steps.service = { state: 'done', detail: 'Skipped (Fast Mode)' };
          state.steps.model   = { state: 'done', detail: 'Skipped (Fast Mode)' };
          pushState();
        }

        // ── Step 4: Start & verify WinVoice backend ──────────────────────
        state.steps.backend = { state: 'active', detail: 'Starting WinVoice server…' };
        state.status = 'Launching WinVoice core services…';
        state.indeterminate = true;
        pushState();

        await startBackendAndWait();
        state.steps.backend = { state: 'done', detail: 'Backend online' };
        state.status = 'WinVoice ready!';
        state.indeterminate = false;
        state.percent = 100;
        pushState();

        await new Promise((r) => setTimeout(r, 400));
        completeAndClose({ ok: true, fastModeOnly: skipAI });
      } catch (err) {
        const currentKey = ['ollama', 'service', 'model', 'backend'].find(
          (k) => state.steps[k].state === 'active'
        );
        if (currentKey) {
          state.steps[currentKey] = { state: 'error', detail: err.message };
        }
        state.indeterminate = false;
        state.status = 'Setup paused';
        state.error = err.message || String(err);
        pushState();
      } finally {
        running = false;
      }
    }

    ipcMain.on('setup:retry', () => executePipeline({ skipAI: false }));
    ipcMain.on('setup:skip', () => executePipeline({ skipAI: true }));
    ipcMain.on('setup:quit', () => {
      cleanupHandlers();
      completeAndClose({ ok: false, cancelled: true });
    });

    setupWin.on('closed', () => {
      if (!finished) {
        cleanupHandlers();
        finished = true;
        resolve({ ok: false, cancelled: true });
      }
    });

    setupWin.loadFile(path.join(__dirname, 'setup.html'));
    setupWin.webContents.once('did-finish-load', () => {
      if (!setupWin.isVisible()) setupWin.show();
      pushState();
      executePipeline({ skipAI: false });
    });
    setupWin.once('ready-to-show', () => {
      if (!setupWin.isVisible()) setupWin.show();
    });
  });
}

module.exports = {
  REQUIRED_MODEL,
  quickCheckReady,
  runSetupWizard,
  fetchOllamaTags,
  findOllama,
  startOllamaService,
};
