// Automated acceptance for the built-in Stage Lenses, driven through the dev host (lenses/_dev/host.html).
//   C:\dev\electron33\electron.exe lenses/_dev/verify.js [lens ...] [--show] [--keep-open]
// Per lens, with real samples: load v1 -> hot-refresh to v2 (same iframe, with prev) -> annotate mode + a REAL mouse
// click (webContents.sendInputEvent) -> pins drawn back -> focus -> screenshots (.tmp/C/shots/<lens>-<n>.png, checked for
// not being flat) -> renderer console errors. Prints a JSON summary; exit code 0 only if everything passed.
'use strict';
const { app, BrowserWindow } = require('electron');
const path = require('path');
const fs = require('fs');
const { pathToFileURL } = require('url');

const REPO = path.resolve(__dirname, '..', '..');
const TMP = path.join(REPO, '.tmp', 'C');
const SHOTS = path.join(TMP, 'shots');
const argv = process.argv.slice(2).filter((a) => !a.startsWith('--'));
const SHOW = process.argv.includes('--show');
const W = 1400, H = 900;

app.setPath('userData', path.join(TMP, 'verify-profile-' + process.pid));
app.commandLine.appendSwitch('ignore-gpu-blocklist');
app.commandLine.appendSwitch('enable-unsafe-swiftshader');
app.commandLine.appendSwitch('force-device-scale-factor', '1');

// ---- per-lens cases ---------------------------------------------------------------------------------------------
// probe(): runs inside the LENS iframe, returns {x, y} (lens viewport px) of a known spot to click in annotate mode.
const CASES = {
  'desktop-web': {
    name: 'index.html', versions: ['samples/web/v1/index.html', 'samples/web/v2/index.html', 'samples/web/v3/index.html'],
    info: (i) => i.sameOrigin === true && i.elements > 5,
    probe: () => {
      const fr = document.querySelector('.dw-frame.cur iframe');
      const fb = fr.getBoundingClientRect();
      const s = fb.width / fr.offsetWidth;
      const el = fr.contentDocument.querySelector('#export-btn, #next-btn');
      const r = el.getBoundingClientRect();
      return { x: fb.left + (r.left + r.width / 2) * s, y: fb.top + (r.top + r.height / 2) * s };
    },
    locator: /^css:#(export-btn|next-btn)$/, anchorKeys: ['x', 'y', 'selector', 'device'],
  },
  'docx-page': {
    name: 'manuscript.docx', versions: ['samples/docx/manuscript_v1.docx', 'samples/docx/manuscript_v2.docx', 'samples/docx/manuscript_v3.docx'],
    info: (i) => i.pages >= 2 && i.paragraphs > 20 && i.tables >= 1,
    probe: () => {
      const el = [...document.querySelectorAll('[data-hb-loc^="p["]')].find((e) => {
        const r = e.getBoundingClientRect(); return r.top > 120 && r.bottom < innerHeight - 40 && e.textContent.trim().length > 20;
      });
      const r = el.getBoundingClientRect();
      return { x: r.left + Math.min(60, r.width / 2), y: r.top + Math.min(8, r.height / 2), expect: el.getAttribute('data-hb-loc') };
    },
    locator: /^p\[\d+\]$/, anchorKeys: ['block'], excerpt: true,
  },
  'xlsx-grid': {
    name: 'subgroup.xlsx', versions: ['samples/xlsx/subgroup_v1.xlsx', 'samples/xlsx/subgroup_v2.xlsx', 'samples/xlsx/subgroup_v3.xlsx'],
    info: (i) => i.sheets >= 2 && i.cells > 1000,
    probe: () => {
      const el = document.querySelector('.xg-cell[data-a="D12"]');
      const r = el.getBoundingClientRect();
      return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    },
    locator: /^原始数据!D12$/, anchorKeys: ['sheet', 'cell', 'row', 'col'], excerpt: true,
  },
  'pptx-deck': {
    name: 'deck.pptx', versions: ['samples/pptx/deck_v1.pptx', 'samples/pptx/deck_v2.pptx', 'samples/pptx/deck_v3.pptx'],
    info: (i) => i.slides >= 6 && i.shapes > 10,
    probe: () => {
      const el = document.querySelector('.pd-main .pd-shape[data-shape="1"]');
      const r = el.getBoundingClientRect();
      return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    },
    locator: /^slide\[\d+\]\/shape\[1\]$/, anchorKeys: ['slide', 'shape', 'name', 'x', 'y'],
  },
  'three-stage': {
    name: 'room.scene.js', versions: ['samples/three/room_v1.scene.js', 'samples/three/room_v2.scene.js', 'samples/three/room_v3.scene.js', 'samples/three/room_v4.scene.js'],
    info: (i) => i.meshes > 3 && i.triangles > 50,
    probe: () => {
      const c = document.querySelector('canvas.ts-gl').getBoundingClientRect();
      return { x: c.left + c.width / 2, y: c.top + c.height * 0.62 };
    },
    locator: /^obj:.+/, anchorKeys: ['object', 'point', 'normal', 'camera'], webgl: 'canvas.ts-gl',
  },
  'media-diff': {
    name: 'forest.png', versions: ['samples/media/forest_v1.png', 'samples/media/forest_v2.png'],
    info: (i) => i.kind === 'image' && i.width > 100,
    probe: () => {
      const r = document.querySelector('.md-view .md-layer-cur').getBoundingClientRect();
      return { x: r.left + r.width * 0.42, y: r.top + r.height * 0.3 };
    },
    locator: /^xy:0\.\d+,0\.\d+$/, anchorKeys: ['x', 'y', 'px'],
    extra: [
      { name: 'interim_tables.pdf', versions: ['samples/media/interim_tables_v1.pdf', 'samples/media/interim_tables_v2.pdf'], info: (i) => i.kind === 'pdf' && i.pages === 2 },
      { name: 'cox_subgroups.py', versions: ['samples/media/cox_subgroups_v1.py', 'samples/media/cox_subgroups_v2.py'], info: (i) => i.kind === 'text' && i.lines > 20 },
    ],
  },
};
// extra chains run load + hot refresh + screenshot only (no click), to cover other file kinds of a lens.
CASES['xlsx-grid'].extra = [{ name: 'visits.csv', versions: ['samples/xlsx/visits.csv'], info: (i) => i.sheets === 1 && i.cells > 100 }];
CASES['three-stage'].extra = [
  { name: 'chair.glb', versions: ['samples/three/chair.glb'], info: (i) => i.meshes >= 6 },
  { name: 'vase.obj', versions: ['samples/three/vase.obj'], info: (i) => i.meshes >= 2 },
];

// ---- helpers ----------------------------------------------------------------------------------------------------
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function flatness(img) {
  const { width, height } = img.getSize();
  if (!width || !height) return { ok: false, why: 'empty image' };
  const bmp = img.toBitmap(); // BGRA
  const colours = new Set();
  let n = 0, sum = 0, sum2 = 0;
  const step = Math.max(1, Math.floor(Math.sqrt((width * height) / 40000)));
  for (let y = 0; y < height; y += step) {
    for (let x = 0; x < width; x += step) {
      const i = (y * width + x) * 4;
      const b = bmp[i], g = bmp[i + 1], r = bmp[i + 2];
      const l = 0.299 * r + 0.587 * g + 0.114 * b;
      sum += l; sum2 += l * l; n++;
      colours.add(((r >> 3) << 10) | ((g >> 3) << 5) | (b >> 3));
    }
  }
  const sd = Math.sqrt(Math.max(0, sum2 / n - (sum / n) ** 2));
  return { ok: sd > 6 && colours.size > 12, sd: +sd.toFixed(1), colours: colours.size, size: [width, height] };
}

async function capture(win, file, rect) {
  await sleep(250);
  const img = await win.webContents.capturePage(rect);
  fs.writeFileSync(file, img.toPNG());
  return flatness(img);
}

async function click(win, x, y) {
  x = Math.round(x); y = Math.round(y);
  const wc = win.webContents;
  wc.sendInputEvent({ type: 'mouseMove', x, y });
  await sleep(40);
  wc.sendInputEvent({ type: 'mouseDown', x, y, button: 'left', clickCount: 1 });
  await sleep(60);
  wc.sendInputEvent({ type: 'mouseUp', x, y, button: 'left', clickCount: 1 });
}

async function runLens(id, port) {
  const C = CASES[id];
  const res = { lens: id, steps: {}, shots: [], errors: [], notes: [] };
  const step = (k, ok, detail) => { res.steps[k] = ok ? 'PASS' : 'FAIL'; if (detail !== undefined) res.notes.push(`${k}: ${typeof detail === 'string' ? detail : JSON.stringify(detail)}`); };
  const win = new BrowserWindow({
    width: W, height: H, show: SHOW, useContentSize: true,
    webPreferences: { offscreen: !SHOW, backgroundThrottling: false },
  });
  if (!SHOW) win.webContents.setFrameRate(30);
  win.webContents.on('console-message', (e, level, message, line, source) => {
    const lv = typeof level === 'number' ? level : ({ error: 3, warning: 2 })[level] || 0;
    if (lv >= 3) res.errors.push(`${message} (${(source || '').split('/').slice(-2).join('/')}:${line})`);
  });
  win.webContents.on('render-process-gone', (e, d) => res.errors.push('render process gone: ' + d.reason));
  const js = (code) => win.webContents.executeJavaScript(code, true);
  const inLens = (fn) => js(`(() => { const w = HB.frame.contentWindow; const f = HB.frame.getBoundingClientRect();
      const p = w.eval(${JSON.stringify('(' + fn.toString() + ')()')}); return p && Object.assign({}, p, { x: p.x + f.left, y: p.y + f.top }); })()`);
  let shotN = 0;
  const shot = async (label, sel) => {
    const file = path.join(SHOTS, `${id}-${++shotN}.png`);
    let rect;
    if (sel) {
      const r = await js(`(() => { const f = HB.frame.getBoundingClientRect(); const e = HB.frame.contentDocument.querySelector(${JSON.stringify(sel)});
        if (!e) return null; const r = e.getBoundingClientRect(); return {x: Math.round(f.left + r.left), y: Math.round(f.top + r.top), width: Math.round(r.width), height: Math.round(r.height)}; })()`);
      if (r && r.width > 4) rect = r;
    }
    const fl = await capture(win, file, rect);
    res.shots.push({ file: path.relative(REPO, file), label, ...fl });
    return fl;
  };
  try {
    await win.loadURL(`http://127.0.0.1:${port}/lenses/_dev/host.html?lens=${id}&auto=0&theme=dark`);
    await js('HB.ready()');
    // 1. v1
    await js(`HB.setChain(${JSON.stringify(C.versions)}, ${JSON.stringify(C.name)})`);
    const r1 = await js('HB.load(0)');
    const info1 = r1.info || {};
    step('1.load-v1', r1.ok && C.info(info1), { ok: r1.ok, error: r1.error, info: info1 });
    await js('HB.frame.contentWindow.__hbMark = "kept"');
    await sleep(500);
    await shot('v1 dark');
    // 2. hot refresh v2 with prev
    const r2 = await js('HB.load(1)');
    const ch = (r2.info && r2.info.changes) || {};
    const total = (ch.added || 0) + (ch.changed || 0) + (ch.removed || 0);
    const kept = await js('HB.frame.contentWindow.__hbMark === "kept"');
    step('2.hot-refresh-v2', r2.ok && total > 0 && kept, { ok: r2.ok, error: r2.error, changes: ch, iframeKept: kept, info: r2.info });
    await sleep(400);
    // 3. annotate mode + real click
    await js('HB.setAnnotate(true)');
    await sleep(300);
    const pt = await inLens(C.probe);
    const waitAnn = js('HB.waitFor("stage:annotate", null, 6000).then((m) => m, (e) => ({ error: String(e) }))');
    await click(win, pt.x, pt.y);
    const ann = await waitAnn;
    const anchorOk = ann.anchor && C.anchorKeys.every((k) => k in ann.anchor);
    const locOk = ann.locator && C.locator.test(ann.locator) && (!pt.expect || pt.expect === ann.locator);
    const exOk = !C.excerpt || (ann.excerpt && ann.excerpt.length > 0);
    step('3.annotate-click', !ann.error && locOk && anchorOk && exOk, { at: [Math.round(pt.x), Math.round(pt.y)], expect: pt.expect, locator: ann.locator, anchor: ann.anchor, excerpt: ann.excerpt, error: ann.error });
    // 4. host echoes the annotation list back (host.html does it on stage:annotate) -> pins
    await sleep(500);
    const pins = await js('HB.frame.contentDocument.querySelectorAll(".hb-pin").length');
    step('4.pin-drawn', pins >= 1, { pins });
    await js('HB.focus(HB.S.annotations[0].locator, HB.S.annotations[0].anchor)');
    await sleep(700);
    // 5. screenshots
    const fl2 = await shot('v2 diff + pin (dark, annotate on)');
    let shotsOk = res.shots.every((s) => s.ok) && fl2.ok;
    if (C.webgl) {
      const g = await shot('webgl canvas only', C.webgl);
      shotsOk = shotsOk && g.ok;
    }
    if (C.versions.length > 2) {
      const r3 = await js('HB.load(2)');
      if (!r3.ok) res.notes.push('v3 failed: ' + r3.error);
      await sleep(600);
      shotsOk = (await shot('v3 dark')).ok && shotsOk;
    }
    await js('HB.setAnnotate(false); HB.S.theme = "light"; document.documentElement.setAttribute("data-theme", "light")');
    const rl = await js(`HB.load(${C.versions.length - 1})`);
    await sleep(600);
    shotsOk = (await shot('last version, light theme')).ok && shotsOk && rl.ok;
    // extra file kinds
    for (const X of C.extra || []) {
      await js(`HB.S.theme = "dark"; document.documentElement.setAttribute("data-theme", "dark"); HB.setAnnotations([]); HB.setChain(${JSON.stringify(X.versions)}, ${JSON.stringify(X.name)})`);
      const a = await js('HB.load(0)');
      let ok = a.ok && X.info(a.info || {});
      let det = { name: X.name, v1: a.info, error: a.error };
      if (X.versions.length > 1) {
        const b = await js('HB.load(1)');
        const c2 = (b.info && b.info.changes) || {};
        ok = ok && b.ok && (c2.added || 0) + (c2.changed || 0) + (c2.removed || 0) > 0;
        det = { ...det, v2changes: c2, error2: b.error };
      }
      await sleep(700);
      const f = await shot(X.name);
      step('extra:' + X.name, ok && f.ok, det);
      if (X.webgl || C.webgl) step('extra-webgl:' + X.name, (await shot(X.name + ' canvas', C.webgl)).ok);
    }
    step('5.screenshots', shotsOk, res.shots.map((s) => `${path.basename(s.file)} sd=${s.sd} colours=${s.colours}`).join('; '));
  } catch (e) {
    step('exception', false, String((e && e.stack) || e));
  }
  step('6.console-clean', res.errors.length === 0, res.errors.length ? res.errors.slice(0, 8) : undefined);
  if (!process.argv.includes('--keep-open')) win.destroy();
  res.pass = Object.values(res.steps).every((s) => s === 'PASS');
  return res;
}

app.whenReady().then(async () => {
  fs.mkdirSync(SHOTS, { recursive: true });
  const { startServer } = await import(pathToFileURL(path.join(__dirname, 'serve.mjs')).href);
  const srv = await startServer({ port: 0 });
  const lenses = argv.length ? argv : Object.keys(CASES);
  const results = [];
  for (const id of lenses) {
    if (!CASES[id]) { results.push({ lens: id, pass: false, steps: { exists: 'FAIL' } }); continue; }
    const r = await runLens(id, srv.port);
    results.push(r);
    console.log(`[verify] ${id}: ${r.pass ? 'PASS' : 'FAIL'}`);
  }
  const summary = {
    pass: results.every((r) => r.pass),
    lenses: Object.fromEntries(results.map((r) => [r.lens, { pass: r.pass, steps: r.steps, notes: r.notes, errors: r.errors, shots: (r.shots || []).map((s) => s.file) }])),
  };
  const out = JSON.stringify(summary, null, 2);
  fs.writeFileSync(path.join(TMP, argv.length ? `verify-summary-${argv.join('+')}.json` : 'verify-summary.json'), out);
  console.log(out);
  await srv.close();
  try { fs.rmSync(path.join(TMP, 'verify-profile-' + process.pid), { recursive: true, force: true }); } catch { /* locked */ }
  app.exit(summary.pass ? 0 : 1);
});
app.on('window-all-closed', () => { /* keep running until done */ });
