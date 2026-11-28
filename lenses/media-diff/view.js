// media-diff — images / PDF pages (swipe · side-by-side · fade · pixel heat-map) and text/code (line + word diff).
// Everything is parsed and diffed here in the browser; the host only hands us target.url / prev.url (ARCHITECTURE §5).
const $ = (id) => document.getElementById(id);
const root = document.querySelector('.lt-root');
const IMG_EXT = ['.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.svg', '.ico', '.avif'];
const ANALYSIS_MAX = 1600; // analysis resolution (longest side) for pixel diff

const S = {
  kind: null,          // image | pdf | text
  mode: 'swipe',       // swipe | side | fade | heat | single
  fade: 0.5,
  swipe: 0.5,
  view: null,          // text: split | unified (null = auto by width)
  page: 1,
  t: { s: 1, tx: 0, ty: 0, fit: true },
  nav: -1,
  expanded: new Set(),
};
let D = null;          // current document model
let loadToken = 0;
const fmt2 = (v) => (Math.round(v * 100) / 100).toFixed(2);
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
const esc = (s) => s.replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

function extOf(name) { const m = /\.[^./\\]+$/.exec(name || ''); return m ? m[0].toLowerCase() : ''; }
function kindOf(name) { const e = extOf(name); return IMG_EXT.includes(e) ? 'image' : e === '.pdf' ? 'pdf' : 'text'; }
function bust(url, n) { return url + (url.includes('?') ? '&' : '?') + 'hbstep=' + encodeURIComponent(n == null ? Date.now() : n); }
function showMsg(t) { const m = $('msg'); m.hidden = !t; m.textContent = t || ''; }

// ------------------------------------------------------------------------------------------------ images
async function loadBitmap(url, name) {
  const buf = await HBLens.fetchBytes(url);
  const isSvg = extOf(name) === '.svg';
  const blob = new Blob([buf], { type: isSvg ? 'image/svg+xml' : '' });
  const u = URL.createObjectURL(blob);
  try {
    const img = new Image();
    img.src = u;
    try { await img.decode(); } catch { throw new Error(`无法解码图像「${name}」（文件损坏或格式不受支持）`); }
    let w = img.naturalWidth, h = img.naturalHeight, scale = 1;
    if (isSvg) {
      if (!w || !h) { w = 1200; h = 800; }
      scale = Math.min(3, Math.max(1, 2000 / Math.max(w, h))); // rasterise vectors crisply
    }
    const c = document.createElement('canvas');
    c.width = Math.round(w * scale); c.height = Math.round(h * scale);
    const g = c.getContext('2d');
    g.drawImage(img, 0, 0, c.width, c.height);
    return { canvas: c, w: c.width, h: c.height, natW: w, natH: h, bytes: buf.byteLength };
  } finally { URL.revokeObjectURL(u); }
}

/** Put the previous version on a canvas of the current size. Same aspect ratio -> scale (re-export at another
 *  resolution); otherwise keep 1:1 pixels anchored top-left (a figure that grew a row should line up, not stretch). */
function alignPrev(prev, cur) {
  if (prev.w === cur.w && prev.h === cur.h) return prev;
  const c = document.createElement('canvas');
  c.width = cur.w; c.height = cur.h;
  const g = c.getContext('2d');
  g.fillStyle = '#fff'; g.fillRect(0, 0, cur.w, cur.h);
  const sameAspect = Math.abs(prev.w / prev.h - cur.w / cur.h) < 0.01 * (cur.w / cur.h);
  if (sameAspect) g.drawImage(prev.canvas, 0, 0, cur.w, cur.h);
  else g.drawImage(prev.canvas, 0, 0);
  return { canvas: c, w: cur.w, h: cur.h, natW: prev.natW, natH: prev.natH };
}

// ------------------------------------------------------------------------------------------------ pdf
let pdfjs = null;
async function pdfLib() {
  if (!pdfjs) {
    pdfjs = await import('../_vendor/pdfjs/legacy/pdf.min.mjs');
    pdfjs.GlobalWorkerOptions.workerSrc = new URL('../_vendor/pdfjs/legacy/pdf.worker.min.mjs', location.href).href;
  }
  return pdfjs;
}
async function openPdf(url) {
  const lib = await pdfLib();
  const data = new Uint8Array(await HBLens.fetchBytes(url));
  const task = lib.getDocument({
    data, cMapUrl: new URL('../_vendor/pdfjs/cmaps/', location.href).href, cMapPacked: true,
    standardFontDataUrl: new URL('../_vendor/pdfjs/standard_fonts/', location.href).href, isEvalSupported: false,
    wasmUrl: new URL('../_vendor/pdfjs/wasm/', location.href).href, iccUrl: new URL('../_vendor/pdfjs/iccs/', location.href).href,
  });
  const doc = await task.promise;
  return { task, doc, pages: doc.numPages, cache: new Map(), text: new Map() };
}
async function pdfPage(P, n, scale) {
  const key = n + '@' + scale;
  if (P.cache.has(key)) return P.cache.get(key);
  const pr = (async () => {
    const page = await P.doc.getPage(n);
    const vp = page.getViewport({ scale });
    const c = document.createElement('canvas');
    c.width = Math.ceil(vp.width); c.height = Math.ceil(vp.height);
    const g = c.getContext('2d');
    g.fillStyle = '#fff'; g.fillRect(0, 0, c.width, c.height);
    await page.render({ canvas: c, viewport: vp }).promise;
    const base = page.getViewport({ scale: 1 });
    return { canvas: c, w: c.width, h: c.height, natW: base.width, natH: base.height };
  })();
  P.cache.set(key, pr);
  return pr;
}
async function pdfText(P, n) {
  if (!P.text.has(n)) P.text.set(n, P.doc.getPage(n).then((p) => p.getTextContent()).then((t) => t.items.map((i) => i.str).join(' ')));
  return P.text.get(n);
}

// ------------------------------------------------------------------------------------------------ pixel diff
function diffImages(cur, prev) {
  const k = Math.min(1, ANALYSIS_MAX / Math.max(cur.w, cur.h));
  const w = Math.max(1, Math.round(cur.w * k)), h = Math.max(1, Math.round(cur.h * k));
  const ca = new OffscreenCanvas(w, h).getContext('2d', { willReadFrequently: true });
  const cb = new OffscreenCanvas(w, h).getContext('2d', { willReadFrequently: true });
  ca.fillStyle = cb.fillStyle = '#fff';
  ca.fillRect(0, 0, w, h); cb.fillRect(0, 0, w, h);
  ca.drawImage(cur.canvas, 0, 0, w, h);
  cb.drawImage(prev.canvas, 0, 0, w, h);
  const A = ca.getImageData(0, 0, w, h).data, B = cb.getImageData(0, 0, w, h).data;
  const heat = new ImageData(w, h);
  const H = heat.data;
  const T = 12, tw = Math.ceil(w / T), th = Math.ceil(h / T);
  const tiles = new Uint16Array(tw * th);
  let diffPx = 0;
  for (let y = 0; y < h; y++) {
    for (let x = 0; x < w; x++) {
      const i = (y * w + x) * 4;
      const d = Math.max(Math.abs(A[i] - B[i]), Math.abs(A[i + 1] - B[i + 1]), Math.abs(A[i + 2] - B[i + 2]));
      const l = 0.299 * A[i] + 0.587 * A[i + 1] + 0.114 * A[i + 2];
      if (d > 24) {
        diffPx++;
        tiles[((y / T) | 0) * tw + ((x / T) | 0)]++;
        const t = Math.min(1, (d - 24) / 140);
        H[i] = 255; H[i + 1] = Math.round(220 * (1 - t)); H[i + 2] = Math.round(40 * (1 - t)); H[i + 3] = 255;
      } else {
        const g = 30 + l * 0.32;
        H[i] = H[i + 1] = H[i + 2] = g; H[i + 3] = 255;
      }
    }
  }
  // connected components over "hot" tiles -> regions
  const hot = (i) => tiles[i] >= 3;
  const seen = new Uint8Array(tw * th);
  let regs = [];
  for (let i = 0; i < tw * th; i++) {
    if (!hot(i) || seen[i]) continue;
    let x0 = 1e9, y0 = 1e9, x1 = -1, y1 = -1;
    const st = [i]; seen[i] = 1;
    while (st.length) {
      const j = st.pop(), tx = j % tw, ty = (j / tw) | 0;
      x0 = Math.min(x0, tx); y0 = Math.min(y0, ty); x1 = Math.max(x1, tx); y1 = Math.max(y1, ty);
      for (let dy = -2; dy <= 2; dy++) for (let dx = -2; dx <= 2; dx++) { // bridge 1-tile gaps (text lines)
        const nx = tx + dx, ny = ty + dy;
        if (nx < 0 || ny < 0 || nx >= tw || ny >= th) continue;
        const q = ny * tw + nx;
        if (!seen[q] && hot(q)) { seen[q] = 1; st.push(q); }
      }
    }
    const pad = 4;
    regs.push([Math.max(0, x0 * T - pad) / w, Math.max(0, y0 * T - pad) / h, Math.min(w, (x1 + 1) * T + pad) / w, Math.min(h, (y1 + 1) * T + pad) / h]);
  }
  // merge overlapping boxes
  let merged = true;
  while (merged) {
    merged = false;
    outer: for (let a = 0; a < regs.length; a++) for (let b = a + 1; b < regs.length; b++) {
      const r = regs[a], q = regs[b];
      if (r[0] <= q[2] && q[0] <= r[2] && r[1] <= q[3] && q[1] <= r[3]) {
        regs[a] = [Math.min(r[0], q[0]), Math.min(r[1], q[1]), Math.max(r[2], q[2]), Math.max(r[3], q[3])];
        regs.splice(b, 1); merged = true; break outer;
      }
    }
  }
  regs.sort((r, q) => (r[1] - q[1]) || (r[0] - q[0]));
  const hc = document.createElement('canvas');
  hc.width = w; hc.height = h;
  hc.getContext('2d').putImageData(heat, 0, 0);
  return { regions: regs, ratio: diffPx / (w * h), heat: hc };
}

// ------------------------------------------------------------------------------------------------ viewer
function paneRect(which) { return (which === 'b' ? $('pane-b') : $('pane-a')).getBoundingClientRect(); }
function sideMode() { return D && D.prev && S.mode === 'side'; }

function applyTransform() {
  const { s, tx, ty } = S.t;
  for (const w of [$('world-a'), $('world-b')]) {
    w.style.transform = `translate(${tx}px,${ty}px) scale(${s})`;
    w.style.setProperty('--s', s);
    w.classList.toggle('pixel', s >= 2);
  }
  $('zoom-pct').textContent = Math.round(s * 100) + '%';
  applySwipe();
  drawPins();
}
function fit() {
  if (!D || !D.frame) return;
  const r = paneRect('a');
  const s = Math.min((r.width - 40) / D.frame.w, (r.height - 40) / D.frame.h, 4);
  S.t = { s, tx: (r.width - D.frame.w * s) / 2, ty: (r.height - D.frame.h * s) / 2, fit: true };
  applyTransform();
}
function zoomAt(px, py, s2) {
  const { s, tx, ty } = S.t;
  s2 = clamp(s2, 0.05, 32);
  S.t = { s: s2, tx: px - (px - tx) * (s2 / s), ty: py - (py - ty) * (s2 / s), fit: false };
  applyTransform();
}
function applySwipe() {
  const sw = $('swipe');
  const cur = D && D.els && D.els.curA;
  if (!cur) return;
  cur.style.clipPath = '';
  cur.style.opacity = '';
  if (!D.prev) return;
  const r = paneRect('a');
  if (S.mode === 'swipe') {
    const x = S.swipe * r.width;
    sw.style.left = x + 'px';
    cur.style.clipPath = `inset(0 0 0 ${Math.max(0, (x - S.t.tx) / S.t.s)}px)`;
  } else if (S.mode === 'fade') {
    cur.style.opacity = S.fade;
  }
}

/** m = the user's preferred compare mode (persisted); without a previous version we just display "single". */
function setMode(m) {
  if (m) S.mode = m;
  const eff = D && D.prev ? S.mode : 'single';
  m = eff;
  root.dataset.mode = m;
  for (const b of $('modes').children) b.classList.toggle('on', b.dataset.mode === m);
  if (D && D.els) {
    const { prevA, curA, heatA } = D.els;
    if (prevA) prevA.style.display = m === 'single' || m === 'heat' ? 'none' : '';
    curA.style.display = m === 'side' || m === 'heat' ? 'none' : '';
    if (heatA) heatA.style.display = m === 'heat' ? '' : 'none';
    const tagA = $('tag-a'), tagB = $('tag-b');
    tagA.className = 'md-tag'; tagB.className = 'md-tag';
    // compact chrome: the host's timeline already says which steps these are; the sides are just 前 / 后
    const compact = document.documentElement.getAttribute('data-chrome') === 'compact';
    const pv = compact ? '前' : `上一版 · 第 ${D.prevStep ?? '?'} 步`, cv = compact ? '后' : `当前 · 第 ${D.step ?? '?'} 步`;
    tagA.textContent = !D.prev || m === 'single' ? '' : m === 'heat' ? '差异热图（红 = 变化大）' : m === 'fade' ? '叠加：滑块调当前版本透明度' : pv;
    tagB.textContent = m === 'side' ? cv : '';
    if (m === 'swipe') { // right-hand label lives in pane A as well
      let r = $('pane-a').querySelector('.md-tag.right');
      if (!r) { r = document.createElement('span'); r.className = 'md-tag right'; $('pane-a').appendChild(r); }
      r.textContent = cv;
    } else $('pane-a').querySelector('.md-tag.right')?.remove();
  }
  if (S.t.fit) fit(); else applyTransform();
  persist();
}

function drawRegions() {
  for (const w of [$('world-a'), $('world-b')]) w.querySelectorAll('.md-reg').forEach((e) => e.remove());
  if (!D || !D.frame || !D.regions) return;
  const { w: W, h: H } = D.frame;
  D.regions.forEach((r, i) => {
    for (const w of [$('world-a'), $('world-b')]) {
      const e = document.createElement('div');
      e.className = 'md-reg' + (D.navCur === i ? ' cur' : '');
      Object.assign(e.style, { left: r[0] * W + 'px', top: r[1] * H + 'px', width: (r[2] - r[0]) * W + 'px', height: (r[3] - r[1]) * H + 'px', borderWidth: `calc(2px / var(--s))` });
      w.appendChild(e);
    }
  });
}

async function showFrame(frame, prevFrame) {
  const A = $('world-a'), B = $('world-b');
  A.innerHTML = ''; B.innerHTML = '';
  const els = {};
  const sized = (c) => { c.style.width = frame.w + 'px'; c.style.height = frame.h + 'px'; return c; };
  if (prevFrame) {
    els.prevA = sized(prevFrame.canvas);
    els.prevA.className = 'md-layer-prev';
    A.appendChild(els.prevA);
  }
  els.curA = sized(frame.canvas);
  els.curA.className = 'md-layer-cur';
  A.appendChild(els.curA);
  const copy = document.createElement('canvas');
  copy.width = frame.canvas.width; copy.height = frame.canvas.height;
  copy.getContext('2d').drawImage(frame.canvas, 0, 0);
  els.curB = sized(copy);
  B.appendChild(els.curB);
  if (prevFrame) {
    // in side-by-side the left pane shows the previous version only
    const dz = diffImages(frame, prevFrame);
    D.regions = dz.regions; D.ratio = dz.ratio;
    els.heatA = sized(dz.heat);
    els.heatA.className = 'md-layer-heat';
    A.appendChild(els.heatA);
  } else { D.regions = null; D.ratio = 0; }
  D.frame = frame; D.els = els;
  drawRegions();
}

// ------------------------------------------------------------------------------------------------ pins (image/pdf)
function annOnThisFrame(a) {
  const an = a.anchor || {};
  if (D.kind === 'pdf') return (an.page || 1) === S.page;
  return true;
}
function toScreen(x, y) { // normalised image coords -> #view coords
  const pa = paneRect(sideMode() ? 'b' : 'a'), v = $('view').getBoundingClientRect();
  return [pa.left - v.left + S.t.tx + x * D.frame.w * S.t.s, pa.top - v.top + S.t.ty + y * D.frame.h * S.t.s];
}
function drawPins() {
  const P = $('pins');
  P.innerHTML = '';
  if (!D || !D.frame || D.kind === 'text') return;
  HBLens.annotations.forEach((a, i) => {
    const an = a.anchor || {};
    if (!annOnThisFrame(a)) return;
    let x = an.x, y = an.y;
    if (an.rect) {
      const [x0, y0, x1, y1] = an.rect;
      const [sx0, sy0] = toScreen(x0, y0), [sx1, sy1] = toScreen(x1, y1);
      const r = document.createElement('div');
      r.className = 'md-rect';
      Object.assign(r.style, { left: sx0 + 'px', top: sy0 + 'px', width: sx1 - sx0 + 'px', height: sy1 - sy0 + 'px' });
      P.appendChild(r);
      x = x0; y = y0;
    }
    if (typeof x !== 'number') return;
    const [sx, sy] = toScreen(x, y);
    const p = document.createElement('div');
    p.className = 'hb-pin' + (D.flashId === a.id ? ' hb-flash' : '');
    p.dataset.state = a.state || 'open';
    p.style.left = sx + 'px'; p.style.top = sy + 'px';
    p.title = `${a.locator}${a.note ? '\n' + a.note : ''}`;
    p.innerHTML = `<span>${i + 1}</span>`;
    P.appendChild(p);
  });
}

// ------------------------------------------------------------------------------------------------ pointer
let drag = null;
$('view').addEventListener('wheel', (e) => {
  if (!D || !D.frame) return;
  e.preventDefault();
  const pa = paneRect(sideMode() && e.clientX > paneRect('b').left ? 'b' : 'a');
  zoomAt(e.clientX - pa.left, e.clientY - pa.top, S.t.s * Math.pow(1.0015, -e.deltaY));
  persist();
}, { passive: false });

$('view').addEventListener('pointerdown', (e) => {
  if (!D || !D.frame || e.button > 1) return;
  if (e.target.closest('.hb-pin')) return;
  const onHandle = e.target.closest('.md-swipe');
  const paneB = sideMode() && e.clientX > paneRect('b').left;
  drag = { x: e.clientX, y: e.clientY, t0: { ...S.t }, moved: false, swipe: !!onHandle, rect: HBLens.annotateMode && e.button === 0 && !onHandle, pane: paneB ? 'b' : 'a' };
  $('view').setPointerCapture(e.pointerId);
});
$('view').addEventListener('pointermove', (e) => {
  if (!drag) return;
  const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
  if (Math.abs(dx) + Math.abs(dy) > 4) drag.moved = true;
  if (drag.swipe) {
    const r = paneRect('a');
    S.swipe = clamp((e.clientX - r.left) / r.width, 0, 1);
    applySwipe();
  } else if (drag.rect) {
    if (!drag.moved) return;
    const v = $('view').getBoundingClientRect(), rb = $('rubber');
    Object.assign(rb.style, { display: 'block', left: Math.min(e.clientX, drag.x) - v.left + 'px', top: Math.min(e.clientY, drag.y) - v.top + 'px', width: Math.abs(dx) + 'px', height: Math.abs(dy) + 'px' });
  } else if (drag.moved) {
    $('view').classList.add('panning');
    S.t = { ...drag.t0, tx: drag.t0.tx + dx, ty: drag.t0.ty + dy, fit: false };
    applyTransform();
  }
});
$('view').addEventListener('pointerup', (e) => {
  if (!drag) return;
  const d = drag; drag = null;
  $('view').classList.remove('panning');
  $('rubber').style.display = 'none';
  if (d.swipe) { persist(); return; }
  const toImg = (cx, cy) => {
    const pa = paneRect(d.pane);
    return [((cx - pa.left - S.t.tx) / S.t.s) / D.frame.w, ((cy - pa.top - S.t.ty) / S.t.s) / D.frame.h];
  };
  if (!d.moved) {
    const [x, y] = toImg(e.clientX, e.clientY);
    if (x < 0 || y < 0 || x > 1 || y > 1) return;
    pointAt(x, y);
  } else if (d.rect) {
    let [x0, y0] = toImg(d.x, d.y), [x1, y1] = toImg(e.clientX, e.clientY);
    [x0, x1] = [clamp(Math.min(x0, x1), 0, 1), clamp(Math.max(x0, x1), 0, 1)];
    [y0, y1] = [clamp(Math.min(y0, y1), 0, 1), clamp(Math.max(y0, y1), 0, 1)];
    if (x1 - x0 < 0.003 || y1 - y0 < 0.003) return;
    const pre = D.kind === 'pdf' ? `page[${S.page}]@` : '';
    HBLens.point({
      locator: `${pre}rect:${fmt2(x0)},${fmt2(y0)},${fmt2(x1)},${fmt2(y1)}`,
      anchor: { x: x0, y: y0, rect: [x0, y0, x1, y1], ...(D.kind === 'pdf' ? { page: S.page } : {}), px: [Math.round(x0 * D.frame.natW), Math.round(y0 * D.frame.natH), Math.round(x1 * D.frame.natW), Math.round(y1 * D.frame.natH)] },
      excerpt: `${Math.round((x1 - x0) * D.frame.natW)}×${Math.round((y1 - y0) * D.frame.natH)} 区域`,
    });
  } else persist();
});
function pointAt(x, y) {
  const pre = D.kind === 'pdf' ? `page[${S.page}]@` : '';
  const px = [Math.round(x * D.frame.natW), Math.round(y * D.frame.natH)];
  const inReg = (D.regions || []).findIndex((r) => x >= r[0] && x <= r[2] && y >= r[1] && y <= r[3]);
  HBLens.point({
    locator: `${pre}xy:${fmt2(x)},${fmt2(y)}`,
    anchor: { x, y, px, ...(D.kind === 'pdf' ? { page: S.page } : {}) },
    excerpt: `${D.kind === 'pdf' ? `第 ${S.page} 页 ` : ''}(${px[0]}, ${px[1]})${inReg >= 0 ? ` · 变动区 ${inReg + 1}` : ''}`,
  });
}

for (const b of $('modes').children) b.onclick = () => setMode(b.dataset.mode);
$('fade').oninput = () => { S.fade = $('fade').value / 100; applySwipe(); persist(); };
$('z-fit').onclick = () => { fit(); persist(); };
$('z-1').onclick = () => { const r = paneRect('a'); zoomAt(r.width / 2, r.height / 2, D && D.kind === 'image' ? D.frame.w / D.frame.natW : 1); persist(); };
$('pg-prev').onclick = () => gotoPage(S.page - 1);
$('pg-next').onclick = () => gotoPage(S.page + 1);
$('prev-chg').onclick = () => navStep(-1);
$('next-chg').onclick = () => navStep(1);
window.addEventListener('resize', () => { if (!D) return; if (D.kind !== 'text') { if (S.t.fit) fit(); else applyTransform(); } });
window.addEventListener('keydown', (e) => {
  if (e.target.closest('input')) return;
  if (e.key === 'F7') { navStep(e.shiftKey ? -1 : 1); e.preventDefault(); }
  if (!D || D.kind === 'text') return;
  if (e.key === '0') fit();
  if (e.key === '1') $('z-1').click();
  if (D.kind === 'pdf' && (e.key === 'PageDown' || e.key === 'ArrowRight')) gotoPage(S.page + 1);
  if (D.kind === 'pdf' && (e.key === 'PageUp' || e.key === 'ArrowLeft')) gotoPage(S.page - 1);
});

// ------------------------------------------------------------------------------------------------ change navigation
function setChip(ch) {
  const total = ch ? ch.added + ch.changed + ch.removed : 0;
  root.toggleAttribute('data-nochg', !D || !D.prev);
  $('chg').innerHTML = ch ? `<span class="a" title="新增">＋${ch.added}</span><span class="c" title="修改">～${ch.changed}</span><span class="r" title="删除">－${ch.removed}</span>` : '';
  $('prev-chg').disabled = $('next-chg').disabled = !total;
}
function navList() {
  if (!D) return [];
  if (D.kind === 'text') return D.hunks.map((h, i) => ({ hunk: i }));
  if (D.kind === 'image') return (D.regions || []).map((r, i) => ({ page: 1, reg: i }));
  const out = [];
  for (const p of D.changedPages) {
    const regs = p === S.page && D.regions ? D.regions.length : (D.pageRegions[p] || []).length;
    for (let i = 0; i < Math.max(1, regs); i++) out.push({ page: p, reg: regs ? i : -1 });
  }
  return out;
}
async function navStep(dir) {
  const L = navList();
  if (!L.length) return;
  const cur = L.findIndex((x) => (D.kind === 'text' ? x.hunk === D.hunkCur : x.page === S.page && x.reg === (D.navCur ?? -1)));
  let i = cur < 0 ? (dir > 0 ? 0 : L.length - 1) : (cur + dir + L.length) % L.length;
  if (cur < 0 && D.kind === 'pdf' && dir > 0) { // first jump: first change at/after the current page
    const j = L.findIndex((x) => x.page >= S.page); if (j >= 0) i = j;
  }
  const it = L[i];
  if (D.kind === 'text') return gotoHunk(it.hunk);
  if (D.kind === 'pdf' && it.page !== S.page) await gotoPage(it.page);
  D.navCur = it.reg;
  drawRegions();
  if (it.reg >= 0 && D.regions && D.regions[it.reg]) zoomToRegion(D.regions[it.reg]);
}
function zoomToRegion(r) {
  const pa = paneRect('a');
  const w = (r[2] - r[0]) * D.frame.w, h = (r[3] - r[1]) * D.frame.h;
  const s = clamp(Math.min(pa.width * 0.6 / w, pa.height * 0.6 / h), S.t.s > 1 ? 1 : 0.1, Math.max(S.t.s, 3));
  const cx = (r[0] + r[2]) / 2 * D.frame.w, cy = (r[1] + r[3]) / 2 * D.frame.h;
  S.t = { s, tx: pa.width / 2 - cx * s, ty: pa.height / 2 - cy * s, fit: false };
  applyTransform();
  persist();
}

// ------------------------------------------------------------------------------------------------ pdf paging
async function renderPdfPage() {
  const scale = 2; // canvas px per PDF pt (≈ 150 dpi); "1:1" shows these pixels unscaled
  const cur = await pdfPage(D.pdf, S.page, scale);
  let prev = null;
  if (D.prevPdf && S.page <= D.prevPdf.pages) prev = await pdfPage(D.prevPdf, S.page, scale);
  else if (D.prevPdf) prev = blankLike(cur);
  D.prev = !!D.prevPdf;
  await showFrame(cur, prev);
  D.pageRegions[S.page] = D.regions || [];
  $('pg-label').textContent = `${S.page} / ${D.pdf.pages}`;
  $('pg-prev').disabled = S.page <= 1;
  $('pg-next').disabled = S.page >= D.pdf.pages;
}
function blankLike(f) {
  const c = document.createElement('canvas'); c.width = f.w; c.height = f.h;
  const g = c.getContext('2d'); g.fillStyle = '#fff'; g.fillRect(0, 0, f.w, f.h);
  return { canvas: c, w: f.w, h: f.h, natW: f.natW, natH: f.natH };
}
async function gotoPage(n) {
  if (!D || D.kind !== 'pdf') return;
  n = clamp(n, 1, D.pdf.pages);
  if (n === S.page) return;
  S.page = n; D.navCur = -1;
  await renderPdfPage();
  setMode(S.mode);
  persist();
}

// ------------------------------------------------------------------------------------------------ text: decode, diff, highlight
function decodeText(buf) {
  const u8 = new Uint8Array(buf);
  const bom = u8[0] === 0xef && u8[1] === 0xbb && u8[2] === 0xbf;
  try { return new TextDecoder('utf-8', { fatal: true }).decode(bom ? u8.subarray(3) : u8); } catch { /* not utf-8 */ }
  try { return new TextDecoder('gb18030').decode(u8); } catch { return new TextDecoder('latin1').decode(u8); }
}
function splitLines(t) { const L = t.replace(/\r\n?/g, '\n').split('\n'); if (L.length > 1 && L[L.length - 1] === '') L.pop(); return L; }

/** Myers O((N+M)D) line diff -> ops [{t:'eq'|'del'|'add', a, b}] (a/b = 0-based old/new indices). */
function myers(A, B) {
  let s = 0;
  while (s < A.length && s < B.length && A[s] === B[s]) s++;
  let ea = A.length, eb = B.length;
  while (ea > s && eb > s && A[ea - 1] === B[eb - 1]) { ea--; eb--; }
  const a = A.slice(s, ea), b = B.slice(s, eb);
  const N = a.length, M = b.length, MAX = N + M;
  const ops = [];
  for (let i = 0; i < s; i++) ops.push({ t: 'eq', a: i, b: i });
  const mid = [];
  if (N === 0) for (let j = 0; j < M; j++) mid.push({ t: 'add', b: s + j });
  else if (M === 0) for (let i = 0; i < N; i++) mid.push({ t: 'del', a: s + i });
  else {
    const off = MAX + 1, V = new Int32Array(2 * MAX + 3), trace = [];
    let found = false;
    for (let d = 0; d <= MAX && !found; d++) {
      if (d > 2500) break; // pathological: give up, fall through to a block replace
      trace.push(V.slice(off - d - 1, off + d + 2));
      for (let k = -d; k <= d; k += 2) {
        let x = k === -d || (k !== d && V[off + k - 1] < V[off + k + 1]) ? V[off + k + 1] : V[off + k - 1] + 1;
        let y = x - k;
        while (x < N && y < M && a[x] === b[y]) { x++; y++; }
        V[off + k] = x;
        if (x >= N && y >= M) { found = true; break; }
      }
    }
    if (!found) {
      for (let i = 0; i < N; i++) mid.push({ t: 'del', a: s + i });
      for (let j = 0; j < M; j++) mid.push({ t: 'add', b: s + j });
    } else {
      let x = N, y = M;
      for (let d = trace.length - 1; d >= 0; d--) {
        const v = trace[d], o = d + 1, k = x - y;
        const get = (kk) => v[o + kk];
        const prevK = k === -d || (k !== d && get(k - 1) < get(k + 1)) ? k + 1 : k - 1;
        const px = d === 0 ? 0 : get(prevK), py = px - prevK;
        while (x > px && y > py) { mid.push({ t: 'eq', a: s + x - 1, b: s + y - 1 }); x--; y--; }
        if (d > 0) { if (x === px) mid.push({ t: 'add', b: s + y - 1 }); else mid.push({ t: 'del', a: s + x - 1 }); }
        x = px; y = py;
      }
      mid.reverse();
    }
  }
  ops.push(...mid);
  for (let i = 0; i < A.length - ea; i++) ops.push({ t: 'eq', a: ea + i, b: eb + i });
  return ops;
}

const WORD_RE = /[㐀-鿿豈-﫿　-〿＀-￯]|[A-Za-z0-9_]+|\s+|[^\sA-Za-z0-9_]/g;
function wordDiff(x, y) {
  const A = x.match(WORD_RE) || [], B = y.match(WORD_RE) || [];
  if (A.length * B.length > 160000) return null;
  const n = A.length, m = B.length, L = Array.from({ length: n + 1 }, () => new Uint16Array(m + 1));
  for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) L[i][j] = A[i] === B[j] ? L[i + 1][j + 1] + 1 : Math.max(L[i + 1][j], L[i][j + 1]);
  const da = [], db = [];
  let i = 0, j = 0, pa = 0, pb = 0;
  while (i < n || j < m) {
    if (i < n && j < m && A[i] === B[j]) { pa += A[i].length; pb += B[j].length; i++; j++; }
    else if (j < m && (i >= n || L[i][j + 1] >= L[i + 1][j])) { db.push([pb, pb + B[j].length]); pb += B[j].length; j++; }
    else { da.push([pa, pa + A[i].length]); pa += A[i].length; i++; }
  }
  const merge = (r) => r.reduce((o, q) => { const l = o[o.length - 1]; if (l && l[1] === q[0]) l[1] = q[1]; else o.push([...q]); return o; }, []);
  const sim = (2 * L[0][0]) / Math.max(1, n + m);
  return { del: merge(da), add: merge(db), sim };
}

const KW = {
  py: 'def class return if elif else for while in not and or is None True False import from as with try except finally raise lambda yield pass break continue global nonlocal assert del async await self',
  js: 'function return if else for while do in of new var let const class extends import from export default try catch finally throw await async yield typeof instanceof this null undefined true false switch case break continue delete void static get set',
  r: 'function return if else for while repeat in next break TRUE FALSE NULL NA Inf NaN library require',
  sql: 'select from where group by order having join left right inner outer on as and or not null insert into values update set delete create table view with union all distinct case when then else end limit',
  sh: 'if then else elif fi for in do done while case esac function return local export echo exit set',
  ps1: 'function param if else elseif foreach for while return switch try catch finally throw begin process end',
  c: 'int float double char void long short unsigned signed struct union enum typedef const static return if else for while do switch case break continue sizeof public private protected class new delete namespace using template typename virtual override bool true false null nullptr fn let mut impl pub use mod match func package var type interface go defer string',
};
const LANG = {
  '.py': 'py', '.js': 'js', '.mjs': 'js', '.cjs': 'js', '.ts': 'js', '.tsx': 'js', '.jsx': 'js', '.json': 'json', '.jsonl': 'json',
  '.r': 'r', '.rmd': 'r', '.sql': 'sql', '.sh': 'sh', '.bash': 'sh', '.ps1': 'ps1', '.bat': 'sh', '.md': 'md', '.css': 'css', '.scss': 'css',
  '.yaml': 'yaml', '.yml': 'yaml', '.toml': 'yaml', '.ini': 'yaml', '.cfg': 'yaml', '.html': 'xml', '.htm': 'xml', '.xml': 'xml',
  '.c': 'c', '.h': 'c', '.cpp': 'c', '.hpp': 'c', '.cs': 'c', '.java': 'c', '.kt': 'c', '.go': 'c', '.rs': 'c', '.php': 'c', '.jl': 'py', '.rb': 'py', '.lua': 'sql',
};
const kwSets = Object.fromEntries(Object.entries(KW).map(([k, v]) => [k, new Set(v.split(' '))]));
function syntax(line, lang) {
  const out = [];
  if (!lang) return out;
  if (lang === 'md') { if (/^\s{0,3}#{1,6}\s/.test(line)) out.push([0, line.length, 't-h']); else if (/^\s*(```|~~~)/.test(line)) out.push([0, line.length, 't-c']); return out; }
  if (lang === 'yaml') {
    const m = /^(\s*[-\w."' ]+?)(\s*[:=])/.exec(line);
    if (/^\s*[#;]/.test(line)) return [[0, line.length, 't-c']];
    if (/^\s*\[.*\]\s*$/.test(line)) return [[0, line.length, 't-h']];
    if (m) out.push([0, m[1].length, 't-f']);
  }
  const cm = { py: '#', r: '#', sh: '#', ps1: '#', yaml: '#', sql: '--', js: '//', c: '//', css: null, json: null, xml: null }[lang];
  const kws = kwSets[lang === 'json' ? 'js' : lang] || null;
  const re = /("(?:\\.|[^"\\])*"?|'(?:\\.|[^'\\])*'?|`(?:\\.|[^`\\])*`?)|(\/\*.*?(?:\*\/|$)|<!--.*?(?:-->|$))|(#|\/\/|--)|(\b0x[0-9a-fA-F]+\b|\b\d[\d_]*(?:\.\d+)?(?:[eE][+-]?\d+)?\b)|([A-Za-z_$][\w$]*)(\s*\()?/g;
  let m;
  while ((m = re.exec(line))) {
    const s = m.index;
    if (m[1]) out.push([s, s + m[1].length, 't-s']);
    else if (m[2]) { if (lang === 'css' || lang === 'js' || lang === 'c' || lang === 'xml') out.push([s, s + m[2].length, 't-c']); }
    else if (m[3]) { if (m[3] === cm) { out.push([s, line.length, 't-c']); break; } }
    else if (m[4]) out.push([s, s + m[4].length, 't-n']);
    else if (m[5]) {
      if (kws && kws.has(m[5])) out.push([s, s + m[5].length, 't-k']);
      else if (m[6]) out.push([s, s + m[5].length, 't-f']);
      if (m[6]) re.lastIndex = s + m[5].length;
    }
  }
  return out;
}
function paint(text, segs, marks, markCls) {
  if (!segs.length && !(marks && marks.length)) return esc(text);
  const cuts = new Set([0, text.length]);
  for (const [a, b] of segs) { cuts.add(a); cuts.add(b); }
  for (const [a, b] of marks || []) { cuts.add(a); cuts.add(b); }
  const pts = [...cuts].sort((x, y) => x - y);
  let html = '';
  for (let i = 0; i < pts.length - 1; i++) {
    const a = pts[i], b = pts[i + 1];
    if (a >= b) continue;
    const seg = segs.find((q) => q[0] <= a && q[1] >= b);
    const mk = marks && marks.some((q) => q[0] <= a && q[1] >= b);
    let piece = esc(text.slice(a, b));
    if (seg) piece = `<span class="${seg[2]}">${piece}</span>`;
    if (mk) piece = `<span class="${markCls}">${piece}</span>`;
    html += piece;
  }
  return html;
}

function buildTextModel(cur, prev) {
  const A = prev ? splitLines(prev) : null, B = splitLines(cur);
  const rows = [];   // unified rows
  const hunks = [];
  const ch = { added: 0, changed: 0, removed: 0 };
  if (!A) { B.forEach((t, j) => rows.push({ t: 'eq', n: j + 1, nt: t })); return { rows, hunks, ch, lines: B.length }; }
  const ops = myers(A, B);
  let i = 0;
  while (i < ops.length) {
    if (ops[i].t === 'eq') { rows.push({ t: 'eq', o: ops[i].a + 1, n: ops[i].b + 1, nt: B[ops[i].b] }); i++; continue; }
    const dels = [], adds = [];
    while (i < ops.length && ops[i].t !== 'eq') { (ops[i].t === 'del' ? dels : adds).push(ops[i]); i++; }
    const h = { start: rows.length, dels: [], adds: [] };
    // pair similar lines as modifications (word diff); the rest are plain deletions / additions
    const pairs = new Map();
    let used = 0;
    for (let d = 0; d < dels.length; d++) {
      for (let k = used; k < adds.length && k < used + 3; k++) {
        const wd = wordDiff(A[dels[d].a], B[adds[k].b]);
        if (wd && wd.sim >= 0.4) { pairs.set(d, { k, wd }); used = k + 1; break; }
      }
    }
    const addPaired = new Map([...pairs.entries()].map(([d, p]) => [p.k, { d, wd: p.wd }]));
    dels.forEach((op, d) => {
      const p = pairs.get(d);
      rows.push({ t: 'del', o: op.a + 1, ot: A[op.a], marks: p ? p.wd.del : null, pair: !!p });
      if (p) ch.changed++; else ch.removed++;
    });
    adds.forEach((op, k) => {
      const p = addPaired.get(k);
      rows.push({ t: 'add', n: op.b + 1, nt: B[op.b], marks: p ? p.wd.add : null, pair: !!p });
      if (!p) ch.added++;
    });
    h.end = rows.length;
    h.pairs = [...pairs.entries()].map(([d, p]) => [d, p.k]);
    h.dels = dels.map((o) => o.a + 1); h.adds = adds.map((o) => o.b + 1);
    hunks.push(h);
  }
  return { rows, hunks, ch, lines: B.length };
}

const CTX = 3;
function foldPlan(rows) {
  // returns array of items: row index or {fold:[from,to)}
  const keep = new Uint8Array(rows.length);
  rows.forEach((r, i) => { if (r.t !== 'eq') for (let k = Math.max(0, i - CTX); k <= Math.min(rows.length - 1, i + CTX); k++) keep[k] = 1; });
  const items = [];
  let i = 0;
  while (i < rows.length) {
    if (keep[i]) { items.push(i); i++; continue; }
    let j = i; while (j < rows.length && !keep[j]) j++;
    const key = rows[i].n + ':' + rows[j - 1].n;
    if (j - i <= 4 || S.expanded.has(key)) for (let k = i; k < j; k++) items.push(k);
    else items.push({ fold: [i, j], key });
    i = j;
  }
  return items;
}

function rowHtml(r, lang, idx, side) {
  // side: undefined = unified; 'o' / 'n' = one side of the split view
  const sg = r.t === 'add' ? '+' : r.t === 'del' ? '−' : ' ';
  const text = r.t === 'del' ? r.ot : r.nt;
  const cls = r.t === 'eq' ? '' : r.t;
  const code = paint(text, syntax(text, lang), r.marks, r.t === 'add' ? 'wd-add' : 'wd-del');
  if (side) {
    const ln = side === 'o' ? r.o : r.n;
    return `<div class="md-r ${cls}${r.pair ? ' mod' : ''}" data-i="${idx}" data-side="${side}" ${ln ? `data-l="${ln}"` : ''}><span class="md-ln">${ln || ''}</span><span class="md-sg">${sg}</span><span class="md-c">${code || ' '}</span></div>`;
  }
  return `<div class="md-r ${cls}" data-i="${idx}" ${r.n ? `data-l="${r.n}"` : `data-ol="${r.o}"`}><span class="md-ln">${r.o || ''}</span><span class="md-ln">${r.n || ''}</span><span class="md-sg">${sg}</span><span class="md-c">${code || ' '}</span></div>`;
}

function renderText() {
  const T = D.text, lang = LANG[extOf(D.name)] || null;
  const host = $('text');
  const top = host.scrollTop;
  host.style.setProperty('--lnw', String(Math.max(D.lines.length, D.prevLines ? D.prevLines.length : 0)).length + 'ch');
  if (!D.prev) {
    host.innerHTML = `<div class="md-code">${T.rows.map((r, i) => `<div class="md-r" data-i="${i}" data-l="${r.n}"><span class="md-ln">${r.n}</span><span class="md-c">${paint(r.nt, syntax(r.nt, lang)) || ' '}</span></div>`).join('')}</div>`;
  } else {
    const view = S.view || (host.clientWidth > 980 ? 'split' : 'unified');
    for (const b of $('tviews').children) b.classList.toggle('on', b.dataset.view === view);
    const plan = foldPlan(T.rows);
    const fold = (it) => `<div class="md-fold" data-key="${it.key}">⋯ 展开 ${it.fold[1] - it.fold[0]} 行未改动的内容（第 ${T.rows[it.fold[0]].n}–${T.rows[it.fold[1] - 1].n} 行）</div>`;
    if (view === 'unified') {
      host.innerHTML = `<div class="md-code">${plan.map((it) => (typeof it === 'number' ? rowHtml(T.rows[it], lang, it) : fold(it))).join('')}</div>`;
    } else {
      // split: walk the plan, aligning each hunk's deletions (left) with additions (right)
      let L = '', R = '';
      const empty = '<div class="md-r empty"><span class="md-ln"></span><span class="md-sg"></span><span class="md-c"> </span></div>';
      let k = 0;
      while (k < plan.length) {
        const it = plan[k];
        if (typeof it !== 'number') { L += fold(it); R += fold(it); k++; continue; }
        const r = T.rows[it];
        if (r.t === 'eq') { L += rowHtml({ ...r, o: r.o }, lang, it, 'o'); R += rowHtml(r, lang, it, 'n'); k++; continue; }
        const dl = [], ad = [];
        while (k < plan.length && typeof plan[k] === 'number' && T.rows[plan[k]].t !== 'eq') { (T.rows[plan[k]].t === 'del' ? dl : ad).push(plan[k]); k++; }
        for (let q = 0; q < Math.max(dl.length, ad.length); q++) {
          L += dl[q] !== undefined ? rowHtml(T.rows[dl[q]], lang, dl[q], 'o') : empty;
          R += ad[q] !== undefined ? rowHtml(T.rows[ad[q]], lang, ad[q], 'n') : empty;
        }
      }
      host.innerHTML = `<div class="md-split"><div class="md-col"><div class="md-code">${L}</div></div><div class="md-col"><div class="md-code">${R}</div></div></div>`;
    }
  }
  host.scrollTop = top;
  markSel();
  drawTextPins();
}
$('text').addEventListener('click', (e) => {
  const f = e.target.closest('.md-fold');
  if (f) { S.expanded.add(f.dataset.key); renderText(); }
});
for (const b of $('tviews').children) b.onclick = () => { S.view = b.dataset.view; renderText(); persist(); };

// text selection & annotation
let tsel = null; // {side, a, b}
function rowInfo(el) {
  const r = el.closest('.md-r');
  if (!r || r.classList.contains('empty')) return null;
  const nl = r.dataset.l, ol = r.dataset.ol;
  if (r.dataset.side === 'o' && !r.classList.contains('del')) { // unchanged line clicked on the left: report its new number
    const row = D.text.rows[+r.dataset.i];
    if (row && row.n) return { side: 'new', line: row.n, row: r };
  }
  const side = r.dataset.side === 'o' ? 'old' : nl ? 'new' : 'old';
  const line = side === 'old' ? +(r.dataset.side === 'o' ? r.querySelector('.md-ln').textContent : ol) : +nl;
  if (!line) return null;
  return { side, line, row: r };
}
function lineText(side, n) {
  const arr = side === 'old' ? D.prevLines : D.lines;
  return (arr && arr[n - 1]) || '';
}
$('text').addEventListener('mousedown', (e) => {
  if (!D || D.kind !== 'text' || e.button !== 0) return;
  const inGutter = e.target.closest('.md-ln');
  if (!inGutter && !HBLens.annotateMode) return;
  const ri = rowInfo(e.target);
  if (!ri) return;
  e.preventDefault();
  if (e.shiftKey && tsel && tsel.side === ri.side) tsel = { side: ri.side, a: tsel.a, b: ri.line };
  else tsel = { side: ri.side, a: ri.line, b: ri.line };
  markSel();
  const move = (ev) => { const q = rowInfo(ev.target); if (q && q.side === tsel.side) { tsel.b = q.line; markSel(); } };
  const up = () => { window.removeEventListener('mousemove', move); window.removeEventListener('mouseup', up); emitTextSel(); };
  window.addEventListener('mousemove', move);
  window.addEventListener('mouseup', up);
});
function markSel() {
  $('text').querySelectorAll('.md-r.sel').forEach((r) => r.classList.remove('sel'));
  if (!tsel) return;
  const [a, b] = [Math.min(tsel.a, tsel.b), Math.max(tsel.a, tsel.b)];
  for (const r of $('text').querySelectorAll('.md-r')) {
    const ri = rowInfo(r);
    if (ri && ri.side === tsel.side && ri.line >= a && ri.line <= b) r.classList.add('sel');
  }
}
function emitTextSel() {
  const [a, b] = [Math.min(tsel.a, tsel.b), Math.max(tsel.a, tsel.b)];
  const pre = tsel.side === 'old' ? 'old:' : '';
  const loc = a === b ? `${pre}L${a}` : `${pre}L${a}-L${b}`;
  const ex = [];
  for (let n = a; n <= Math.min(b, a + 4); n++) ex.push(lineText(tsel.side, n));
  HBLens.point({ locator: loc, anchor: { line: a, end: b, side: tsel.side }, excerpt: ex.join('\n').trim().slice(0, 200) });
}
function rowFor(side, line) {
  for (const r of $('text').querySelectorAll('.md-r')) {
    if (side === 'new' && r.dataset.side === 'o') continue;
    const ri = rowInfo(r); if (ri && ri.side === side && ri.line === line) return r;
  }
  return null;
}
function drawTextPins() {
  $('text').querySelectorAll('.hb-pin').forEach((p) => p.remove());
  HBLens.annotations.forEach((a, i) => {
    const an = a.anchor || {};
    if (!an.line) return;
    const r = rowFor(an.side || 'new', an.line);
    if (!r) return;
    const p = document.createElement('div');
    p.className = 'hb-pin';
    p.dataset.state = a.state || 'open';
    p.style.left = '12px'; p.style.top = '16px';
    p.title = a.locator + (a.note ? '\n' + a.note : '');
    p.innerHTML = `<span>${i + 1}</span>`;
    r.querySelector('.md-ln').appendChild(p);
  });
}
function gotoHunk(i) {
  D.hunkCur = i;
  $('text').querySelectorAll('.hunk-cur').forEach((r) => r.classList.remove('hunk-cur'));
  const h = D.text.hunks[i];
  const els = [...$('text').querySelectorAll('.md-r')].filter((r) => +r.dataset.i >= h.start && +r.dataset.i < h.end);
  if (!els.length) return;
  els.forEach((r) => r.classList.add('hunk-cur'));
  els[0].scrollIntoView({ block: 'center' });
}

// ------------------------------------------------------------------------------------------------ focus / annotations
HBLens.onAnnotations(() => { if (!D) return; if (D.kind === 'text') drawTextPins(); else drawPins(); });
HBLens.onMode(() => {});
HBLens.onFocus(async (m) => {
  if (!D) return;
  const an = m.anchor || parseLocator(m.locator || '');
  if (!an) return;
  const ann = HBLens.annotations.find((a) => a.locator === m.locator);
  if (D.kind === 'text') {
    const r = rowFor(an.side || 'new', an.line);
    if (!r) return;
    r.scrollIntoView({ block: 'center' });
    r.classList.remove('flash'); void r.offsetWidth; r.classList.add('flash');
    const pin = r.querySelector('.hb-pin');
    if (pin) { pin.classList.remove('hb-flash'); void pin.offsetWidth; pin.classList.add('hb-flash'); }
    return;
  }
  if (D.kind === 'pdf' && an.page && an.page !== S.page) await gotoPage(an.page);
  const pa = paneRect(sideMode() ? 'b' : 'a');
  const x = an.rect ? (an.rect[0] + an.rect[2]) / 2 : an.x, y = an.rect ? (an.rect[1] + an.rect[3]) / 2 : an.y;
  const sx = S.t.tx + x * D.frame.w * S.t.s, sy = S.t.ty + y * D.frame.h * S.t.s;
  if (sx < 30 || sy < 30 || sx > pa.width - 30 || sy > pa.height - 30) {
    S.t = { ...S.t, tx: pa.width / 2 - x * D.frame.w * S.t.s, ty: pa.height / 2 - y * D.frame.h * S.t.s, fit: false };
  }
  D.flashId = ann && ann.id;
  applyTransform();
  D.flashId = null;
});
function parseLocator(l) {
  let m = /^(?:page\[(\d+)\]@)?xy:([\d.]+),([\d.]+)$/.exec(l);
  if (m) return { page: m[1] ? +m[1] : undefined, x: +m[2], y: +m[3] };
  m = /^(?:page\[(\d+)\]@)?rect:([\d.]+),([\d.]+),([\d.]+),([\d.]+)$/.exec(l);
  if (m) return { page: m[1] ? +m[1] : undefined, rect: [+m[2], +m[3], +m[4], +m[5]], x: +m[2], y: +m[3] };
  m = /^(old:)?L(\d+)(?:-L(\d+))?$/.exec(l);
  if (m) return { side: m[1] ? 'old' : 'new', line: +m[2], end: +(m[3] || m[2]) };
  return null;
}

function persist() {
  if (!D) return;
  HBLens.setState({
    kind: D.kind, mode: S.mode, fade: S.fade, swipe: S.swipe, page: S.page, view: S.view,
    zoom: S.t.fit ? 'fit' : { s: S.t.s, tx: S.t.tx, ty: S.t.ty }, scrollTop: D.kind === 'text' ? $('text').scrollTop : undefined,
  });
}
$('text').addEventListener('scroll', () => { clearTimeout(S._st); S._st = setTimeout(persist, 300); });

// ------------------------------------------------------------------------------------------------ load
HBLens.onLoad(async (msg) => {
  const my = ++loadToken;
  const t = msg.target || {};
  const name = t.name || (t.path || t.url || '').split(/[\\/]/).pop();
  const kind = kindOf(name);
  const st = msg.state || {};
  const firstOfKind = !D || D.kind !== kind;
  if (st.kind === kind) {
    if (st.mode) S.mode = st.mode;
    if (st.fade != null) S.fade = st.fade;
    if (st.swipe != null) S.swipe = st.swipe;
    if (st.page) S.page = st.page;
    if (st.view) S.view = st.view;
    if (st.zoom && st.zoom !== 'fit') S.t = { ...st.zoom, fit: false };
    else if (st.zoom === 'fit') S.t.fit = true;
  } else if (firstOfKind) { S.t.fit = true; S.page = 1; }
  const stepN = msg.step ? msg.step.n : null;
  $('title').textContent = name;
  $('title').title = t.path || t.url || '';
  $('step').textContent = stepN != null ? `第 ${stepN} 步` : '';
  root.dataset.kind = kind;
  root.toggleAttribute('data-noprev', !msg.prev);
  showMsg('');
  const curUrl = bust(t.url, stepN), prevUrl = msg.prev ? bust(msg.prev.url, msg.prev.step) : null;
  const nd = { kind, name, step: stepN, prevStep: msg.prev ? msg.prev.step : null, prev: !!msg.prev, regions: null, pageRegions: {}, changedPages: [] };
  try {
    if (kind === 'image') {
      const [cur, prev] = await Promise.all([loadBitmap(curUrl, name), prevUrl ? loadBitmap(prevUrl, name).catch((e) => { console.warn('prev image', e); return null; }) : null]);
      if (my !== loadToken) return null;
      if (prev) prev.aligned = alignPrev(prev, cur);
      const sameSize = D && D.frame && D.kind === 'image' && D.frame.w === cur.w && D.frame.h === cur.h;
      nd.prev = !!prev;
      D = nd;
      await showFrame(cur, prev && prev.aligned);
      if (!sameSize && !(st.kind === kind && st.zoom && st.zoom !== 'fit')) S.t.fit = true;
      setMode();
      const n = D.regions ? D.regions.length : 0;
      D.ch = { added: 0, changed: n || (prev && D.ratio > 0 ? 1 : 0), removed: 0 };
      setChip(D.ch);
      drawPins();
      return { kind, format: extOf(name).slice(1), width: cur.natW, height: cur.natH, changes: D.ch,
        diffRatio: prev ? +D.ratio.toFixed(4) : undefined, sizeChanged: prev ? (prev.natW !== cur.natW || prev.natH !== cur.natH) : undefined };
    }
    if (kind === 'pdf') {
      const [pdf, prevPdf] = await Promise.all([openPdf(curUrl), prevUrl ? openPdf(prevUrl).catch((e) => { console.warn('prev pdf', e); return null; }) : null]);
      if (my !== loadToken) return null;
      for (const old of [D && D.pdf, D && D.prevPdf]) if (old && old !== pdf && old !== prevPdf) old.task.destroy();
      nd.pdf = pdf; nd.prevPdf = prevPdf; nd.prev = !!prevPdf;
      D = nd;
      S.page = clamp(S.page, 1, pdf.pages);
      const ch = { added: 0, changed: 0, removed: 0 };
      if (prevPdf) {
        ch.added = Math.max(0, pdf.pages - prevPdf.pages);
        ch.removed = Math.max(0, prevPdf.pages - pdf.pages);
        for (let p = 1; p <= Math.min(pdf.pages, prevPdf.pages); p++) {
          let changed = (await pdfText(pdf, p)) !== (await pdfText(prevPdf, p));
          if (p <= 40) { // low-res pixel compare catches graphics-only edits
            const a = await pdfPage(pdf, p, 0.6), b = await pdfPage(prevPdf, p, 0.6);
            const dz = diffImages(a, b);
            D.pageRegions[p] = dz.regions;
            changed = changed || dz.regions.length > 0;
          }
          if (changed) { ch.changed++; D.changedPages.push(p); }
        }
        for (let p = prevPdf.pages + 1; p <= pdf.pages; p++) D.changedPages.push(p);
      }
      await renderPdfPage();
      if (my !== loadToken) return null;
      if (!(st.kind === kind && st.zoom && st.zoom !== 'fit') && firstOfKind) S.t.fit = true;
      setMode();
      D.ch = ch;
      setChip(ch);
      drawPins();
      const p1 = await pdfPage(pdf, S.page, 2);
      return { kind, pages: pdf.pages, page: S.page, width: Math.round(p1.natW), height: Math.round(p1.natH), changes: ch, changedPages: D.changedPages, regionsOnPage: (D.regions || []).length };
    }
    // text / code
    const [cb, pb] = await Promise.all([HBLens.fetchBytes(curUrl), prevUrl ? HBLens.fetchBytes(prevUrl).catch(() => null) : null]);
    if (my !== loadToken) return null;
    const cur = decodeText(cb), prev = pb ? decodeText(pb) : null;
    nd.prev = prev != null;
    nd.lines = splitLines(cur); nd.prevLines = prev != null ? splitLines(prev) : null;
    if (nd.lines.length > 200000) throw new Error(`文件过大（${nd.lines.length} 行），只支持 20 万行以内的文本`);
    nd.text = buildTextModel(cur, prev);
    nd.hunkCur = -1;
    const keepScroll = D && D.kind === 'text' ? $('text').scrollTop : (st.kind === 'text' ? st.scrollTop : 0);
    D = nd;
    root.dataset.mode = 'text';
    renderText();
    $('text').scrollTop = keepScroll || 0;
    setChip(nd.prev ? nd.text.ch : null);
    return { kind: 'text', language: LANG[extOf(name)] || 'plain', lines: nd.lines.length, prevLines: nd.prevLines ? nd.prevLines.length : undefined, hunks: nd.text.hunks.length, changes: nd.prev ? nd.text.ch : { added: 0, changed: 0, removed: 0 } };
  } catch (e) {
    if (my === loadToken) {
      showMsg(`无法显示「${name}」\n${e.message || e}`);
      setChip(null);
    }
    throw e;
  }
});
