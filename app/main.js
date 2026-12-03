// AmeHarness Electron shell.
//   electron .                                    attach to a live facade (HUB/server.json + /api/health) or spawn `python board.py serve --port 0`
//   electron . -- --session <sid> [--port N]      open a specific session / spawn the kernel on a fixed port
//   electron . -- --shot <scene> <out.png> [--size 1680x1000] [--query "a=b&c=d"] [--drive <name>] [--keep-hub]
//       real kernel in a fresh temp HUB -> `python demo/seed.py --scene <scene> --url <kernel>` -> load -> wait for
//       window.__HB_READY -> optional drive (real mouse/keyboard events, app/drives.js) -> capture.
//       Renderer console errors fail the shot. Always offscreen (show:false); nothing ever pops onto the desktop.
// Processes are only ever ended by exact PID (taskkill /PID <pid> /T /F) or through the kernel's own exact-PID stop,
// and only while we still hold the live child handle (a child that has exited is forgotten at once: its PID may
// already belong to someone else).
'use strict';
const { app, BrowserWindow, Menu, shell, ipcMain, dialog, Tray, nativeImage, screen, Notification } = require('electron');
const path = require('node:path');
const fs = require('node:fs');
const os = require('node:os');
const http = require('node:http');
const { spawn, spawnSync } = require('node:child_process');

const ROOT = path.resolve(__dirname, '..');
const TMP = path.join(os.tmpdir(), 'ameharness');
const bundledPython = path.join(ROOT, 'runtime', 'python', 'python.exe');
const PY = process.env.HB_PYTHON || (fs.existsSync(bundledPython) ? bundledPython : 'python');
if (app.isPackaged && !process.env.HARNESS_HUB_LOCATION) {
  process.env.HARNESS_HUB_LOCATION = path.join(app.getPath('appData'), 'ameharness', 'hub_location.json');
}
const TITLE_H = 32;
const ICON = path.join(__dirname, 'icon', 'harness.ico');
const ICON_PNG = path.join(__dirname, 'icon', 'harness-256.png');

/* ---------------------------------------------------------------- argv */
function parseArgs(argv) {
  const a = { shot: null, out: null, size: '1680x1000', session: null, port: null, query: '', drive: null, userData: null, keep: false, base: null, show: false };
  for (let i = 0; i < argv.length; i++) {
    const x = argv[i];
    const next = () => argv[++i];
    if (x === '--shot') { a.shot = next(); a.out = next(); }
    else if (x === '--size') a.size = next();
    else if (x === '--session') a.session = next();
    else if (x === '--port') a.port = next();
    else if (x === '--query') a.query = next() || '';
    else if (x === '--drive') a.drive = next();
    else if (x === '--keep-hub') a.keep = true;
    else if (x === '--probe') a.probe = true;
    else if (x === '--base') a.base = next(); // dev: shoot an already-running facade (scene = session id)
    else if (x === '--selftest') a.selftest = true;
    else if (x === '--hidden') a.hidden = true; // started at login: stay in the tray until called
    else if (x === '--seed') a.seed = next(); // interactive demo: seed this scene into the (scratch) hub if it holds no demo yet
    else if (x === '--batch') a.batch = next(); // "<file>:<drive>[:<query>],…" — seed once, reload + drive + capture each into <out dir>
    else if (x.startsWith('--user-data-dir=')) a.userData = x.slice('--user-data-dir='.length);
    else if (x === '--user-data-dir') a.userData = next();
  }
  return a;
}
const args = parseArgs(process.argv.slice(1));
const HEADLESS = !!(args.shot || args.selftest);

fs.mkdirSync(TMP, { recursive: true });
if (HEADLESS) {
  for (const n of fs.readdirSync(TMP)) { // a run can't delete its own profile while Chromium holds it; sweep stale ones
    if (!n.startsWith('profile-shot-')) continue;
    const p = path.join(TMP, n);
    try { if (Date.now() - fs.statSync(p).mtimeMs > 10 * 60 * 1000) fs.rmSync(p, { recursive: true, force: true }); } catch {}
  }
}
// A profile directory named by the caller (--user-data-dir) is the caller's: used, never removed. Only the scratch
// profile a headless run makes for itself is cleaned up afterwards.
const ownProfile = HEADLESS && !args.userData;
// The interactive profile (window layout, panel widths) must survive temp cleanup: the packaged app keeps it under
// %APPDATA%\ameharness, a source checkout under the temp folder as before.
const uiProfile = app.isPackaged ? path.join(app.getPath('appData'), 'ameharness', 'profile-ui') : path.join(TMP, 'profile-ui');
const userData = args.userData || (HEADLESS ? fs.mkdtempSync(path.join(TMP, 'profile-shot-')) : uiProfile);
app.setPath('userData', userData);
if (!app.requestSingleInstanceLock()) {
  app.quit();
  return;
}
app.commandLine.appendSwitch('user-data-dir', userData);
if (HEADLESS) {
  app.commandLine.appendSwitch('force-device-scale-factor', '1');
  app.commandLine.appendSwitch('ignore-gpu-blocklist');
  app.commandLine.appendSwitch('enable-unsafe-swiftshader');
}
app.commandLine.appendSwitch('disable-features', 'CalculateNativeWinOcclusion');

/* ---------------------------------------------------------------- processes we own (exact PIDs only) */
const owned = []; // {pid, name, child}: children we started and have not yet seen exit
function killPid(pid) { try { spawnSync('taskkill', ['/PID', String(pid), '/T', '/F'], { stdio: 'ignore', windowsHide: true }); } catch {} }
/** Until its 'exit' has been seen the OS keeps the child's PID reserved for it (we hold its handle), so the PID is
 *  still that very process; afterwards the number may be anyone's and must not be touched. */
const running = (child) => !!child && child.exitCode === null && child.signalCode === null;
function own(child, name) { const rec = { pid: child.pid, name, child }; owned.push(rec); return rec; }
function disown(rec) { const i = owned.indexOf(rec); if (i >= 0) owned.splice(i, 1); }
function killChild(child) { if (running(child)) killPid(child.pid); }
function killOwned() {
  while (owned.length) {
    const rec = owned.pop();
    if (rec.child.exitCode === null && rec.child.signalCode === null) killPid(rec.pid);
    try { rec.closeLog?.(); } catch {}
  }
}
function hubDir(env = process.env) {
  if (env.HARNESS_HUB_DIR) return env.HARNESS_HUB_DIR;
  try {
    let pointer = env.HARNESS_HUB_POINTER;
    if (!pointer && process.platform === 'win32' && env.APPDATA) {
      const preferred = path.join(env.APPDATA, 'AmeHarness', 'hub.json');
      const legacy = path.join(env.APPDATA, 'HarnessBoard', 'hub.json');
      pointer = !fs.existsSync(preferred) && fs.existsSync(legacy) ? legacy : preferred;
    }
    if (pointer) {
      const val = JSON.parse(fs.readFileSync(path.resolve(ROOT, pointer), 'utf8'));
      const sel = val && typeof val === 'object' ? (val.hub_dir || val.hubDir) : val;
      if (typeof sel === 'string' && sel.trim() && fs.existsSync(path.parse(path.resolve(sel.trim())).root)) return sel.trim();
    }
  } catch {}
  try {
    const config = env.HARNESS_HUB_LOCATION || path.join(ROOT, 'hub_location.json');
    const cfg = JSON.parse(fs.readFileSync(path.resolve(ROOT, config), 'utf8'));
    // same rule as the kernel: a configured path on a volume this machine does not have falls back to the default
    if (cfg && cfg.hub_dir && fs.existsSync(path.parse(path.resolve(String(cfg.hub_dir))).root)) return cfg.hub_dir;
  } catch {}
  return path.join(os.homedir(), '.gemini', 'harness_hub');
}

function normHubKey(p) {
  if (!p) return '';
  const resolved = path.resolve(String(p)).replace(/[\\/]+$/, '');
  return process.platform === 'win32' ? resolved.toLowerCase() : resolved;
}
function reqJson(method, url, body = null, timeout = 2000, extraHeaders = {}) {
  return new Promise((resolve) => {
    const data = body == null ? null : Buffer.from(JSON.stringify(body), 'utf8');
    const headers = { ...(extraHeaders && typeof extraHeaders === 'object' ? extraHeaders : {}) };
    if (data) {
      headers['Content-Type'] = 'application/json';
      headers['Content-Length'] = data.length;
    }
    const req = http.request(url, {
      method,
      timeout,
      headers,
    }, (res) => {
      let out = '';
      res.setEncoding('utf8');
      res.on('data', (c) => { out += c; });
      res.on('end', () => { try { resolve({ status: res.statusCode, json: JSON.parse(out) }); } catch { resolve({ status: res.statusCode, json: null }); } });
    });
    req.on('timeout', () => { req.destroy(); resolve(null); });
    req.on('error', () => resolve(null));
    if (data) req.write(data);
    req.end();
  });
}
function getJson(url, timeout = 1500) { return reqJson('GET', url, null, timeout); }
async function findLiveFacade() {
  try {
    const targetHub = hubDir();
    const info = JSON.parse(fs.readFileSync(path.join(targetHub, 'server.json'), 'utf8'));
    const url = info.url || (info.port ? `http://127.0.0.1:${info.port}` : null);
    if (!url) return null;
    const r = await getJson(`${url}/api/health`);
    if (!r || r.status !== 200 || !r.json || !r.json.ok) return null;
    if (r.json.hub && normHubKey(r.json.hub) !== normHubKey(targetHub)) return null;
    return url;
  } catch { return null; }
}
function spawnKernel({ env = process.env, port = 0, log } = {}) {
  return new Promise((resolve, reject) => {
    const child = spawn(PY, ['board.py', 'serve', '--port', String(port)], { cwd: ROOT, env: { ...env, PYTHONIOENCODING: 'utf-8', PYTHONUNBUFFERED: '1' }, windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] });
    const rec = own(child, 'kernel');
    const logStream = log ? fs.createWriteStream(log, { flags: 'a' }) : null;
    const closeLog = () => { if (logStream && !logStream.destroyed) logStream.end(); };
    rec.closeLog = closeLog;
    let buf = '', done = false;
    const timer = setTimeout(() => { if (!done) { done = true; reject(new Error('kernel printed no start JSON within 20s')); } }, 20000);
    child.stdout.setEncoding('utf8');
    child.stdout.on('data', (chunk) => {
      if (logStream && !logStream.destroyed) logStream.write(chunk);
      if (done) return;
      buf += chunk;
      const nl = buf.indexOf('\n');
      if (nl < 0) return;
      const line = buf.slice(0, nl).trim();
      done = true; clearTimeout(timer);
      try { const j = JSON.parse(line); if (!j.ok) throw new Error(line); resolve({ url: j.url || `http://127.0.0.1:${j.port}`, pid: child.pid }); }
      catch { reject(new Error(`kernel first line is not the start JSON: ${line.slice(0, 200)}`)); }
    });
    child.stderr.setEncoding('utf8');
    child.stderr.on('data', (c) => { if (logStream && !logStream.destroyed) logStream.write(c); });
    child.on('exit', (code) => { closeLog(); disown(rec); if (!done) { done = true; clearTimeout(timer); reject(new Error(`kernel exited with ${code}`)); } });
    child.on('error', (e) => { closeLog(); if (child.pid === undefined) disown(rec); if (!done) { done = true; clearTimeout(timer); reject(e); } });
  });
}
function runSeed(scene, env, url) {
  return new Promise((resolve, reject) => {
    const seed = process.env.HB_SEED || path.join(ROOT, 'demo', 'seed.py');
    const child = spawn(PY, [seed, '--scene', scene, '--url', url], { cwd: ROOT, env: { ...env, PYTHONIOENCODING: 'utf-8' }, windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] });
    const rec = own(child, 'seed');
    let out = '', err = '';
    child.stdout.setEncoding('utf8'); child.stderr.setEncoding('utf8');
    child.stdout.on('data', (c) => { out += c; });
    child.stderr.on('data', (c) => { err += c; });
    const timer = setTimeout(() => killChild(child), 300000);
    child.on('exit', (code) => {
      clearTimeout(timer);
      disown(rec);
      const last = out.trim().split(/\r?\n/).pop() || '';
      if (code !== 0) { reject(new Error(`seed.py exited ${code}\n${err.slice(-3000)}`)); return; }
      try { resolve({ ...JSON.parse(last), stderr: err.slice(-2000) }); } catch { reject(new Error(`seed.py last line is not JSON: ${last.slice(0, 300)}`)); }
    });
    child.on('error', reject);
  });
}
/** Stop every running/queued turn in a scratch hub through the v2 kernel's exact-PID stop. */
async function stopTurns(hub, env, baseUrl = null) {
  let n = 0;
  let sids = [];
  let token = '';
  try { token = fs.readFileSync(path.join(hub, '.hb_token'), 'utf8').trim(); } catch {}
  const headers = token ? { 'X-HB-Token': token } : {};
  if (baseUrl) {
    const sr = await getJson(`${baseUrl}/api/sessions`, 2500);
    sids = ((sr && sr.json && sr.json.sessions) || []).map((s) => s.id).filter(Boolean);
    let httpOk = sids.length > 0;
    for (const sid of sids) {
      const r = await reqJson('POST', `${baseUrl}/api/sessions/${encodeURIComponent(sid)}/stop`, { clear_queues: true }, 5000, headers);
      if (r && r.status === 200 && r.json && Array.isArray(r.json.stopped)) n += r.json.stopped.length;
      else httpOk = false;
    }
    if (httpOk) return n;
    n = 0;
  }
  const listRes = spawnSync(PY, ['board.py', 'sessions'], { cwd: ROOT, env, encoding: 'utf8', windowsHide: true, timeout: 10000 });
  if (listRes.status === 0 && listRes.stdout) {
    try { sids = (JSON.parse(listRes.stdout).sessions || []).map((s) => s.id).filter(Boolean); } catch {}
  }
  for (const sid of sids) {
    const st = spawnSync(PY, ['board.py', 'stop', '-s', sid, '--all', '--clear-queues'], { cwd: ROOT, env, encoding: 'utf8', windowsHide: true, timeout: 20000 });
    if (st.status === 0 && st.stdout) {
      try { const j = JSON.parse(st.stdout); n += Array.isArray(j.stopped) ? j.stopped.length : 1; } catch {}
    }
  }
  return n;
}

/* ---------------------------------------------------------------- window */
// Told to the preload (never to page content): an automated run may expose its test hooks to the drive scripts.
const SHELL_FLAGS = HEADLESS ? ['--hb-headless'] : [];
function clampBounds(saved, defW, defH) {
  const b = saved && typeof saved === 'object' ? saved : {};
  let w = Number.isFinite(b.width) ? Math.max(820, Math.round(b.width)) : defW;
  let h = Number.isFinite(b.height) ? Math.max(560, Math.round(b.height)) : defH;
  const hasPos = Number.isFinite(b.x) && Number.isFinite(b.y);
  const probe = hasPos ? { x: Math.round(b.x), y: Math.round(b.y), width: w, height: h } : { x: 0, y: 0, width: w, height: h };
  try {
    const area = (hasPos ? screen.getDisplayMatching(probe) : screen.getPrimaryDisplay()).workArea;
    w = Math.min(w, area.width);
    h = Math.min(h, area.height);
    if (hasPos) {
      const x = Math.max(area.x, Math.min(Math.round(b.x), area.x + area.width - w));
      const y = Math.max(area.y, Math.min(Math.round(b.y), area.y + area.height - h));
      return { x, y, width: w, height: h, maximized: !!b.maximized };
    }
  } catch {}
  return { width: w, height: h, maximized: !!b.maximized };
}
function makeWindow({ width, height, show, persist = false }) {
  const box = persist ? clampBounds(prefs().bounds, width, height) : { width, height, maximized: false };
  const win = new BrowserWindow({
    width: box.width, height: box.height,
    ...(box.x != null ? { x: box.x, y: box.y } : {}),
    useContentSize: true, show,
    backgroundColor: '#fff8ff',
    title: 'AmeHarness',
    icon: ICON,
    // Our title bar is the only window chrome; Windows draws the caption buttons over it. Offscreen runs have no
    // caption at all (nothing native is captured), and a hidden window with a custom hit-test would swallow input.
    ...(HEADLESS ? { frame: false } : { titleBarStyle: 'hidden', titleBarOverlay: { color: '#f0d1f1', symbolColor: '#4d23cf', height: TITLE_H } }),
    autoHideMenuBar: true,
    webPreferences: { backgroundThrottling: false, contextIsolation: true, nodeIntegration: false, spellcheck: false, preload: path.join(__dirname, 'preload.js'), additionalArguments: SHELL_FLAGS },
  });
  win.webContents.setWindowOpenHandler(({ url }) => { if (/^https?:/.test(url)) shell.openExternal(url); return { action: 'deny' }; });
  if (persist) {
    let saveTimer = null;
    const writeBounds = () => {
      if (win.isDestroyed()) return;
      const max = win.isMaximized();
      const b = max ? (prefs().bounds || win.getNormalBounds()) : win.getBounds();
      savePrefs({ bounds: { x: b.x, y: b.y, width: b.width, height: b.height, maximized: max } });
    };
    const scheduleSave = () => { clearTimeout(saveTimer); saveTimer = setTimeout(writeBounds, 250); };
    win.on('move', scheduleSave);
    win.on('resize', scheduleSave);
    win.on('maximize', scheduleSave);
    win.on('unmaximize', scheduleSave);
    if (box.maximized) win.once('ready-to-show', () => { if (!win.isDestroyed()) win.maximize(); });
  }
  return win;
}
// Shell capabilities belong to the top-level workbench document only: a call arriving from any sub-frame (a lens, or
// a page / game being previewed inside one) is refused before anything else happens.
ipcMain.handle('hb:capture', async (e, rect) => {
  if (e.senderFrame !== e.sender.mainFrame) return null;
  const win = BrowserWindow.fromWebContents(e.sender);
  if (!win) return null;
  const r = rect && rect.width > 0 && rect.height > 0 ? { x: Math.max(0, Math.round(rect.x)), y: Math.max(0, Math.round(rect.y)), width: Math.round(rect.width), height: Math.round(rect.height) } : undefined;
  const img = await e.sender.capturePage(r);
  return new Uint8Array(img.toPNG());
});
ipcMain.handle('hb:pickDir', async (e, opts) => {
  if (e.senderFrame !== e.sender.mainFrame) return null;
  const win = BrowserWindow.fromWebContents(e.sender);
  const r = await dialog.showOpenDialog(win || undefined, {
    title: (opts && opts.title) || '选择文件夹',
    defaultPath: (opts && opts.defaultPath) || undefined,
    properties: ['openDirectory', 'createDirectory'],
  });
  return r.canceled || !r.filePaths || !r.filePaths.length ? null : r.filePaths[0];
});

// Something now needs the person (ui/notify.js decides what counts). Shown only while the workbench is not in front,
// never in the shell's own automated runs; clicking it brings the window back. On Windows it goes through the tray
// icon, which needs no installed shortcut and respects the system's quiet hours.
const notes = new Set(); // keeps a shown Notification alive until it is clicked or goes away
ipcMain.on('hb:notify', (e, note) => {
  if (HEADLESS || e.senderFrame !== e.sender.mainFrame) return;
  const win = BrowserWindow.fromWebContents(e.sender);
  if (!win || (win.isVisible() && !win.isMinimized() && win.isFocused())) return;
  const title = String((WORDS.notify || {})[note && note.kind] || '').replace('{who}', String((note && note.who) || ''));
  if (!title) return;
  const body = String((note && note.text) || '');
  if (process.platform === 'win32' && tray.icon) { tray.icon.displayBalloon({ title, content: body || title, icon: nativeImage.createFromPath(ICON_PNG), respectQuietTime: true }); return; }
  if (!Notification.isSupported()) return;
  const n = new Notification({ title, body });
  notes.add(n);
  n.on('click', () => { notes.delete(n); showMain(); });
  n.on('close', () => notes.delete(n));
  n.show();
});

/* ---------------------------------------------------------------- tray + background */
// Closing the workbench only hides it: the kernel and every running turn keep going, the tray icon brings the window
// back, and only the tray's quit ends the app. The tray's words are data (app/shell.json).
const tray = { icon: null, main: null, quitting: false };
const WORDS = (() => { try { return JSON.parse(fs.readFileSync(path.join(__dirname, 'shell.json'), 'utf8')).words || {}; } catch { return {}; } })();
const W = (k) => WORDS[k] || '';
const prefsFile = () => path.join(app.getPath('userData'), 'shell.json');
function prefs() { try { return JSON.parse(fs.readFileSync(prefsFile(), 'utf8')) || {}; } catch { return {}; } }
function savePrefs(patch) { try { fs.writeFileSync(prefsFile(), JSON.stringify({ ...prefs(), ...patch })); } catch {} }
function showMain() {
  const w = tray.main;
  if (!w || w.isDestroyed()) return;
  if (w.isMinimized()) w.restore();
  if (!w.isVisible()) w.show();
  w.focus();
}
function paintTrayMenu() {
  const items = [{ label: W('open'), click: showMain }, { type: 'separator' }];
  if (app.isPackaged) { // the login item starts this very exe, hidden; a source checkout has nothing stable to start
    items.push({ label: W('autostart'), type: 'checkbox', checked: app.getLoginItemSettings({ args: ['--hidden'] }).openAtLogin,
      click: (mi) => app.setLoginItemSettings({ openAtLogin: mi.checked, args: ['--hidden'] }) }, { type: 'separator' });
  }
  items.push({ label: W('quit'), click: () => { tray.quitting = true; app.quit(); } });
  tray.icon.setContextMenu(Menu.buildFromTemplate(items));
}
function startTray(win) {
  tray.main = win;
  tray.icon = new Tray(nativeImage.createFromPath(ICON));
  tray.icon.setToolTip(W('tray'));
  tray.icon.on('click', showMain);
  tray.icon.on('balloon-click', showMain);
  paintTrayMenu();
  win.on('close', (e) => {
    if (tray.quitting) return;
    e.preventDefault();
    win.hide();
  });
}

/* ---------------------------------------------------------------- interactive */
async function interactive() {
  Menu.setApplicationMenu(null);
  const win = makeWindow({ width: 1680, height: 1000, show: false, persist: !args.probe });
  // Show the window as soon as it has something to show. Waiting on 'ready-to-show' alone left the app running with
  // its window hidden for good (seen 2026-11-29, packaged and from source alike), so the first finished or failed
  // load shows it too, and a timer is the last resort.
  const reveal = () => { if (!win.isDestroyed() && !win.isVisible()) { win.show(); win.focus(); } };
  if (!args.probe && !args.hidden) {
    win.once('ready-to-show', reveal);
    win.webContents.once('did-finish-load', reveal);
    win.webContents.once('did-fail-load', reveal);
    setTimeout(reveal, 8000);
  }
  // The app has no menu, so the usual reload keys are wired here: F5 / Ctrl+R pick up a new workbench without
  // closing the window (the server and its turns keep running either way).
  win.webContents.on('before-input-event', (ev, input) => {
    if (input.type === 'keyDown' && (input.key === 'F5' || (input.control && !input.shift && input.key.toLowerCase() === 'r'))) {
      ev.preventDefault();
      win.webContents.reload();
    }
  });
  const fail = (msg) => win.loadURL('data:text/html;charset=utf-8,' + encodeURIComponent(
    `<body style="background:#fff8ff;color:#4d23cf;font:14px 'Microsoft YaHei UI';display:grid;place-items:center;height:100vh;margin:0"><pre style="white-space:pre-wrap;border:2px solid #e75252;padding:16px;max-width:620px">${msg.replace(/</g, '&lt;')}</pre></body>`));
  let base = await findLiveFacade();
  const attached = !!base;
  if (!base) {
    try { base = (await spawnKernel({ port: args.port || 0, log: path.join(TMP, `kernel-${process.pid}.log`) })).url; }
    catch (e) {
      fail(String(e.message || e));
      if (args.probe) { process.stdout.write(JSON.stringify({ ok: false, error: String(e.message || e) }) + '\n'); app.exit(1); }
      return;
    }
  }
  const q = new URLSearchParams(args.query);
  if (args.session) q.set('session', args.session);
  if (args.seed) {
    const have = await getJson(`${base}/api/sessions`);
    const demo = ((have && have.json && have.json.sessions) || []).find((x) => String(x.id).startsWith('demo-') && x.status !== 'archived');
    if (!demo) {
      win.loadURL('data:text/html;charset=utf-8,' + encodeURIComponent('<body style="margin:0;background:#fff8ff"><div style="margin:80px auto;width:60%;display:grid;gap:16px"><i style="height:24px;background:#d8c9ec"></i><i style="height:18px;width:80%;background:#d8c9ec"></i><i style="height:18px;width:66%;background:#d8c9ec"></i></div></body>'));
      try {
        const seeded = await runSeed(args.seed, process.env, base);
        for (const [k2, v] of new URLSearchParams(seeded.query || '')) if (!q.has(k2)) q.set(k2, v);
        if (!q.has('session')) q.set('session', seeded.session);
      } catch (e) { fail(String(e.message || e)); return; }
    } else if (!q.has('session')) q.set('session', demo.id);
  }
  const url = `${base}/${q.toString() ? '?' + q : ''}`;
  if (!args.probe) startTray(win);
  await win.loadURL(url).catch(() => {});
  if (args.probe) {
    const title = await win.webContents.executeJavaScript('new Promise(r => setTimeout(() => r(document.title), 1500))').catch(() => null);
    process.stdout.write(JSON.stringify({ ok: !!title, attached, url, title, owned: owned.map((p) => p.pid) }) + '\n');
    killOwned();
    app.exit(title ? 0 : 1);
  }
}

/* ---------------------------------------------------------------- shot / selftest */
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/** Two frames a few hundred ms apart from a page whose clock really runs, with nothing on the desktop: Chromium's
 *  offscreen rendering (webPreferences.offscreen) paints into memory at a real frame rate, so SMIL pulses and stepped
 *  CSS animations advance; the window is never shown, focused or put on the taskbar. Returns the changed-pixel count
 *  inside the wire layer's band (chat edge -> topology -> rail). */
async function motionPair(url, dir, w, hgt) {
  const win = new BrowserWindow({ width: w, height: hgt, useContentSize: true, show: false, frame: false, skipTaskbar: true, focusable: false, backgroundColor: '#fff8ff',
    webPreferences: { offscreen: true, backgroundThrottling: false, contextIsolation: true, nodeIntegration: false, spellcheck: false, preload: path.join(__dirname, 'preload.js'), additionalArguments: SHELL_FLAGS } });
  const wc = win.webContents;
  let last = null, frames = 0;
  wc.on('paint', (_e, _dirty, image) => { last = image; frames++; });
  wc.setFrameRate(30);
  try {
    await win.loadURL(url);
    const t0 = Date.now(); let ready = null;
    while (Date.now() - t0 < 45000) { ready = await wc.executeJavaScript('window.__HB_READY || null').catch(() => null); if (ready) break; await sleep(200); }
    if (!ready) return { ok: false, error: 'not ready' };
    await sleep(2200);
    const band = await wc.executeJavaScript(`(() => { const c = document.getElementById('chat').getBoundingClientRect(); const r = document.querySelector('.art-rail').getBoundingClientRect(); const b = document.getElementById('board').getBoundingClientRect(); return { x: Math.round(c.right - 30), y: Math.round(b.top), w: Math.round(r.right - c.right + 30), h: Math.round(b.height) }; })()`);
    const grab = async () => { const n = frames; wc.invalidate(); const t1 = Date.now(); while (frames === n && Date.now() - t1 < 2000) await sleep(16); return last; };
    const pulses = () => wc.executeJavaScript(`[...document.querySelectorAll('#wires .pulse')].map((p) => { const r = p.getBoundingClientRect(); return Math.round(r.left) + ',' + Math.round(r.top); })`).catch(() => []);
    const pa = await pulses();
    const a = await grab();
    await sleep(420);
    const b = await grab();
    const pb = await pulses();
    const moved = pa.filter((p, i) => p !== pb[i]).length;
    if (!a || !b) return { ok: false, error: `no painted frames (${frames})` };
    fs.writeFileSync(path.join(dir, 'motion-a.png'), a.toPNG());
    fs.writeFileSync(path.join(dir, 'motion-b.png'), b.toPNG());
    const sa = a.getSize(), A = a.toBitmap(), B = b.toBitmap();
    const k = sa.width / w; // device pixels per CSS pixel
    let diff = 0;
    for (let y = Math.round(band.y * k); y < Math.min(sa.height, Math.round((band.y + band.h) * k)); y++) {
      for (let x = Math.round(band.x * k); x < Math.min(sa.width, Math.round((band.x + band.w) * k)); x++) {
        const i = (y * sa.width + x) * 4;
        if (A[i] !== B[i] || A[i + 1] !== B[i + 1] || A[i + 2] !== B[i + 2]) diff++;
      }
    }
    return { ok: diff > 0 && moved > 0, diff, pulses: pa.length, moved, band, frames, size: `${sa.width}x${sa.height}` };
  } finally { win.destroy(); }
}
async function headless() {
  const [w, hgt] = String(args.size).split('x').map(Number);
  const out = args.out ? path.resolve(args.out) : null;
  if (out && !args.batch) fs.mkdirSync(path.dirname(out), { recursive: true });
  const errors = [];
  const report = { scene: args.shot || 'selftest', out, ok: false };
  let tmpHub = null, env = process.env, win = null;
  try {
    let url;
    const scene = args.shot || 'orchestra';
    const q = new URLSearchParams(args.query);
    if (args.base) { q.set('session', scene); url = `${args.base.replace(/\/$/, '')}/?${q}`; }
    else {
      tmpHub = fs.mkdtempSync(path.join(TMP, 'hub-'));
      env = { ...process.env, HARNESS_HUB_DIR: tmpHub };
      const k = await spawnKernel({ env, port: 0, log: path.join(tmpHub, 'kernel.log') });
      report.kernel = k.url;
      const seeded = await runSeed(args.selftest ? 'selftest' : scene, env, k.url);
      report.seed = { session: seeded.session, skipped: seeded.skipped || [], kernel_caps: seeded.caps || null };
      const sq = new URLSearchParams(seeded.query || '');
      sq.set('session', seeded.session);
      for (const [k2, v] of q) sq.set(k2, v);
      url = `${k.url}/?${sq}`;
      report.session = seeded.session;
      report.hub = tmpHub;
    }
    report.url = url;
    win = makeWindow({ width: w || 1680, height: hgt || 1000, show: !!args.show });
    const wc = win.webContents;
    wc.on('console-message', (_e, level, message, line, sourceId) => {
      if (level >= 3) errors.push(`console.error: ${message} (${String(sourceId).replace(/^https?:\/\/[^/]+/, '')}:${line})`);
    });
    wc.on('did-fail-load', (_e, code, desc, failedUrl, isMain) => { if (isMain) errors.push(`load failed ${code} ${desc} ${failedUrl}`); });
    wc.on('render-process-gone', (_e, d) => errors.push(`renderer gone: ${d.reason}`));
    await win.loadURL(url);
    const t0 = Date.now();
    let ready = null;
    while (Date.now() - t0 < 45000) {
      ready = await wc.executeJavaScript('window.__HB_READY || null').catch(() => null);
      if (ready) break;
      await sleep(200);
    }
    report.ready = ready;
    if (!ready) errors.push('timeout: window.__HB_READY not set within 45s');
    // offscreen windows don't advance composited animations: entrance animations (which start at opacity 0) would
    // freeze invisible, so offscreen runs show every pop-in at rest from the start
    await wc.executeJavaScript(`document.documentElement.classList.add('still')`).catch(() => null);
    if (ready && !ready.ok) errors.push(`not ready: ${ready.error}`);
    const drives = require('./drives.js');
    const captureOf = async (wcx, file) => {
      // entrance animations start at opacity 0 and an offscreen window's clock may not advance: freeze them at rest
      await wcx.executeJavaScript(`(() => { document.documentElement.classList.add('still'); for (const e of document.querySelectorAll('*')) getComputedStyle(e).opacity; return document.body.offsetHeight; })()`).catch(() => null);
      await sleep(400);
      wcx.invalidate();
      await wcx.executeJavaScript('new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(() => r(true))))').catch(() => null);
      await sleep(120);
      const img = await wcx.capturePage();
      fs.writeFileSync(file, img.toPNG());
      const sw = await wcx.executeJavaScript('({sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth})').catch(() => null);
      if (sw && sw.sw > sw.cw) errors.push(`${path.basename(file)}: horizontal overflow ${sw.sw} > ${sw.cw}`);
      return img.getSize();
    };
    const capture = (file) => captureOf(wc, file);
    if (ready && args.batch) {
      report.batch = [];
      const dir = out;
      fs.mkdirSync(dir, { recursive: true });
      win.destroy();
      for (const item of args.batch.split(',').map((x) => x.trim()).filter(Boolean)) {
        const [file, drive, extra] = item.split(':');
        const u = new URL(url);
        for (const [k2, v] of new URLSearchParams(extra || '')) u.searchParams.set(k2, v);
        if (file === 'motion') {
          const m = await motionPair(u.toString(), dir, w || 1680, hgt || 1000).catch((e) => ({ ok: false, error: String(e && e.message || e) }));
          report.motion = m;
          if (!m.ok) errors.push(`motion: ${m.error || 'the wire layer did not change between the two frames'}`);
          report.batch.push({ file: 'motion-a/b', drive: '-', ok: !!m.ok, diff: m.diff });
          continue;
        }
        // a fresh offscreen window per picture: input routing does not survive re-navigation of a hidden window
        const w2 = makeWindow({ width: w || 1680, height: hgt || 1000, show: false });
        const wc2 = w2.webContents;
        wc2.on('console-message', (_e, level, message, line, sourceId) => { if (level >= 3) errors.push(`${file}: console.error: ${message} (${String(sourceId).replace(/^https?:\/\/[^/]+/, '')}:${line})`); });
        await w2.loadURL(u.toString());
        const t1 = Date.now(); let r2 = null;
        while (Date.now() - t1 < 45000) { r2 = await wc2.executeJavaScript('window.__HB_READY || null').catch(() => null); if (r2) break; await sleep(200); }
        await wc2.executeJavaScript(`document.documentElement.classList.add('still')`).catch(() => null);
        let res = null;
        if (r2 && drive && drive !== '-') {
          const fn = drives[drive];
          if (!fn) { errors.push(`unknown drive ${drive}`); w2.destroy(); continue; }
          res = await fn(drives.ctx(wc2, w2, { hub: tmpHub, env, report })).catch((e) => ({ ok: false, checks: [{ name: 'threw', ok: false, detail: String(e.message || e) }] }));
          if (res && res.ok === false) errors.push(`${file}: drive ${drive} failed: ${JSON.stringify((res.checks || []).filter((c) => !c.ok))}`);
        } else await sleep(1500);
        const pageErrs = await wc2.executeJavaScript('window.__HB_ERRORS || []').catch(() => []);
        for (const e of pageErrs) errors.push(`${file}: page error: ${e}`);
        const sz = await captureOf(wc2, path.join(dir, file + '.png'));
        report.batch.push({ file, drive, ok: !!(r2 && r2.ok) && !(res && res.ok === false), size: `${sz.width}x${sz.height}` });
        w2.destroy();
      }
    } else {
      const ctx = drives.ctx(wc, win, { hub: tmpHub, env, report });
      if (ready && args.selftest) {
        const st = require('./selftest.js');
        const res = await st.run(ctx);
        report.selftest = res;
        if (!res.ok) errors.push(`selftest failed: ${JSON.stringify(res.checks.filter((c) => !c.ok))}`);
      } else if (ready && args.drive) {
        const fn = drives[args.drive];
        if (!fn) throw new Error(`unknown --drive ${args.drive}; have: ${Object.keys(drives).filter((k) => k !== 'ctx').join(', ')}`);
        const res = await fn(ctx);
        report.drive = res;
        if (res && res.ok === false) errors.push(`drive ${args.drive} failed: ${JSON.stringify((res.checks || []).filter((c) => !c.ok))}`);
      } else await sleep(900);
      const pageErrs = await wc.executeJavaScript('window.__HB_ERRORS || []').catch(() => []);
      for (const e of pageErrs) errors.push('page error: ' + e);
      if (out) { const sz = await capture(out); report.size = `${sz.width}x${sz.height}`; }
    }
    report.ok = !!(ready && ready.ok) && errors.length === 0;
  } catch (e) {
    errors.push(String(e && e.stack || e));
  } finally {
    if (win && !win.isDestroyed()) { try { win.destroy(); } catch {} }
    if (tmpHub) { report.stopped = await stopTurns(tmpHub, env, report.kernel); }
    killOwned();
    if (tmpHub && !args.keep) {
      await sleep(200);
      for (let i = 0; i < 10; i++) {
        try { fs.rmSync(tmpHub, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 }); } catch {}
        if (!fs.existsSync(tmpHub)) break;
        await sleep(600);
      }
      if (fs.existsSync(tmpHub)) report.leftover = tmpHub;
    }
  }
  report.errors = errors;
  process.stdout.write(JSON.stringify(report, null, 1) + '\n');
  if (!report.ok) process.stderr.write(`[shot] FAILED\n${errors.map((e) => '  - ' + e).join('\n')}\n`);
  if (ownProfile) { try { fs.rmSync(userData, { recursive: true, force: true }); } catch {} }
  app.exit(report.ok ? 0 : 1);
}

/* ---------------------------------------------------------------- lifecycle */
app.on('second-instance', () => {
  const win = tray.main && !tray.main.isDestroyed() ? tray.main : BrowserWindow.getAllWindows()[0];
  if (!win) return;
  if (win.isMinimized()) win.restore();
  if (!win.isVisible()) win.show();   // a second double-click must always bring a window up
  win.focus();
});
app.on('window-all-closed', () => { if (!HEADLESS && !tray.icon) app.quit(); }); // with the tray, the window only hides
app.on('before-quit', () => { tray.quitting = true; });
app.on('will-quit', killOwned);
process.on('exit', killOwned);
for (const sig of ['SIGINT', 'SIGTERM']) process.on(sig, () => { killOwned(); process.exit(130); });
app.whenReady().then(() => (HEADLESS ? headless() : interactive())).catch((e) => {
  process.stderr.write(String(e && e.stack || e) + '\n');
  killOwned();
  app.exit(1);
});
