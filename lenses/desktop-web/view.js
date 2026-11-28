/* desktop-web — a page running inside a simulated computer / tablet / phone.
 * - shells: 复古 (beige CRT, Win9x window + taskbar, PDA) / 现代 (slim bezel, tabbed browser window, glass devices)
 * - devices: Desktop 1440×900 · Tablet 820×1180 · Mobile 390×844, scaled to fit the stage
 * - every stage:load hot-reloads the page in a double-buffered iframe (URL carries the step) and keeps the scroll position
 * - diff vs prev (same-origin only): both HTML sources are parsed statically and aligned element by element
 *   (Myers over tag#id.class keys, then text/attribute comparison); added/changed elements are boxed on the live page,
 *   changed CSS/JS files are listed; 前后对比 shows both versions side by side or under a slider
 * - annotate: capture layer -> normalised xy + elementFromPoint -> CSS selector; drag -> rect
 */
(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const root = document.querySelector('.lt-root');
  const DEV = {
    desktop: { w: 1440, h: 900, label: 'Desktop 1440×900' },
    tablet: { w: 820, h: 1180, label: 'Tablet 820×1180' },
    mobile: { w: 390, h: 844, label: 'Mobile 390×844' },
  };
  const S = { shell: 'retro', device: 'desktop', cmp: false, cmpMode: 'side', split: 0.5, hl: true, nav: -1 };
  let D = null;           // {target, curUrl, prevUrl, sameOrigin, marks, removed, resources, title}
  let M = null;           // main machine {el, scaler, viewport, frames, ...}
  let MP = null;          // previous-version machine (side-by-side compare)
  let loadToken = 0;
  let scale = 1;
  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
  const fmt2 = (v) => (Math.round(v * 100) / 100).toFixed(2);
  const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  function bust(url, n) {
    const u = new URL(url, location.href);
    u.searchParams.set('hbstep', n == null ? Date.now() : n);
    return u.href;
  }
  function showMsg(t) { $('msg').hidden = !t; $('msg').textContent = t || ''; }
  function hhmm() { const d = new Date(); return String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0'); }

  // ---------------------------------------------------------------------------------------------- machines
  function buildMachine(role) {
    const node = $('machine-tpl').content.firstElementChild.cloneNode(true);
    const m = {
      role, scaler: node, el: node.querySelector('.dw-machine'), viewport: node.querySelector('.dw-viewport'),
      frames: node.querySelector('.dw-frames'), boxes: node.querySelector('.dw-boxes'), pins: node.querySelector('.dw-pins'),
      capture: node.querySelector('.dw-capture'), rubber: node.querySelector('.dw-rubber'), split: node.querySelector('.dw-split'),
      cur: null, under: null,
    };
    if (role === 'main') wireCapture(m);
    m.split.querySelector('i').addEventListener('pointerdown', (e) => {
      e.preventDefault();
      const move = (ev) => { const r = m.viewport.getBoundingClientRect(); S.split = clamp((ev.clientX - r.left) / r.width, 0, 1); applySplit(); };
      const up = () => { window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', up); persist(); };
      window.addEventListener('pointermove', move); window.addEventListener('pointerup', up);
    });
    return m;
  }
  function styleMachine(m) {
    const d = DEV[S.device];
    m.el.dataset.shell = S.shell;
    m.el.dataset.device = S.device;
    m.viewport.style.width = d.w + 'px';
    m.viewport.style.height = d.h + 'px';
    const title = (D && D.title) || '';
    m.el.querySelector('.dw-wtitle').textContent = title || '—';
    m.el.querySelector('.dw-task').textContent = title || '—';
    m.el.querySelector('.dw-url').textContent = D ? (m.role === 'prev' ? D.prevShown : D.shownUrl) : '';
    m.el.querySelector('.dw-clock').textContent = hhmm();
    m.el.querySelector('.dw-time').textContent = hhmm();
    m.el.querySelector('.dw-label').textContent = m.role === 'prev' ? `上一版 · 第 ${D && D.prevStep != null ? D.prevStep : '?'} 步` : `当前 · 第 ${D && D.step != null ? D.step : '?'} 步`;
  }
  function layout() {
    if (!M) return;
    const row = $('row');
    const side = S.cmp && S.cmpMode === 'side' && MP;
    root.dataset.cmp = S.cmp ? S.cmpMode : '';
    if (!S.cmp) root.removeAttribute('data-cmp');
    row.dataset.cmp = S.cmp ? S.cmpMode : '';
    for (const m of [M, MP]) if (m) { m.el.style.transform = 'none'; styleMachine(m); }
    if (MP) MP.scaler.style.display = side ? '' : 'none';
    const nw = M.el.offsetWidth, nh = M.el.offsetHeight + (side ? 40 : 0);
    // compact chrome (host shows the readouts): a thin margin, so the page fills the stage's usable width
    const pad = document.documentElement.getAttribute('data-chrome') === 'compact' ? 12 : 32;
    const availW = (row.clientWidth - pad - (side ? 28 : 0)) / (side ? 2 : 1), availH = row.clientHeight - pad;
    scale = Math.min(availW / nw, availH / nh, 1);
    for (const m of [M, side ? MP : null]) {
      if (!m) continue;
      m.el.style.transform = `scale(${scale})`;
      m.scaler.style.width = nw * scale + 'px';
      m.scaler.style.height = M.el.offsetHeight * scale + 'px';
      m.scaler.style.marginTop = side ? 40 * scale + 'px' : '0';
    }
    $('scale-pct').textContent = `缩放 ${Math.round(scale * 100)}%`;
    $('dims').textContent = DEV[S.device].label;
    for (const b of $('shells').children) b.classList.toggle('on', b.dataset.shell === S.shell);
    for (const b of $('devices').children) b.classList.toggle('on', b.dataset.device === S.device);
    for (const b of $('cmp-modes').children) b.classList.toggle('on', b.dataset.cmp === S.cmpMode);
    $('cmp-btn').classList.toggle('on', S.cmp);
    $('hl-btn').classList.toggle('on', S.hl);
    applySplit();
    redraw();
  }
  function applySplit() {
    if (!M || !M.cur) return;
    const slider = S.cmp && S.cmpMode === 'slider' && M.under;
    M.cur.style.clipPath = slider ? `inset(0 0 0 ${S.split * DEV[S.device].w}px)` : '';
    if (M.under) M.under.style.display = slider ? '' : 'none';
    M.split.style.left = S.split * DEV[S.device].w + 'px';
  }

  // ---------------------------------------------------------------------------------------------- frames
  function frameDoc(fr) {
    try { const d = fr && fr.querySelector('iframe').contentDocument; return d && d.body ? d : null; } catch { return null; }
  }
  function frameWin(fr) { try { return fr.querySelector('iframe').contentWindow; } catch { return null; } }
  function scrollOf(fr) { const w = frameWin(fr); try { return { x: w.scrollX || 0, y: w.scrollY || 0 }; } catch { return { x: 0, y: 0 }; } }
  /** Load url into a new hidden frame of machine m; resolves with the frame once loaded (or after a timeout). */
  function loadFrame(m, url, cls) {
    return new Promise((ok) => {
      const fr = document.createElement('div');
      fr.className = 'dw-frame next ' + (cls || '');
      const ifr = document.createElement('iframe');
      ifr.setAttribute('title', 'page');
      ifr.setAttribute('allow', 'clipboard-read; clipboard-write; fullscreen');
      let done = false;
      const fin = (timedOut) => { if (done) return; done = true; fr.timedOut = !!timedOut; ok(fr); };
      ifr.addEventListener('load', () => fin(false), { once: true });
      setTimeout(() => fin(true), 15000);
      ifr.src = url;
      fr.appendChild(ifr);
      m.frames.appendChild(fr);
    });
  }
  async function restoreScroll(fr, pos) {
    const w = frameWin(fr);
    if (!w || !pos || (!pos.x && !pos.y)) return;
    for (let i = 0; i < 3; i++) { try { w.scrollTo(pos.x, pos.y); } catch { return; } await sleep(60); }
  }
  function hookFrame(fr) {
    const w = frameWin(fr), doc = frameDoc(fr);
    if (!w || !doc) return;
    w.addEventListener('scroll', () => { redraw(); clearTimeout(S.pt); S.pt = setTimeout(persist, 250); }, { passive: true });
    w.addEventListener('resize', redraw);
    // normal interaction: clicks go to the page; we additionally report what was pointed at
    doc.addEventListener('click', (e) => {
      if (HBLens.annotateMode) return;
      const el = e.target && e.target.nodeType === 1 ? e.target : null;
      if (!el) return;
      const p = describe(doc, el, e.clientX, e.clientY);
      HBLens.select(p);
    }, true);
  }

  // ---------------------------------------------------------------------------------------------- selectors & annotation
  function cssPath(doc, el) {
    if (!el || el === doc.documentElement) return 'html';
    if (el === doc.body) return 'body';
    const uniq = (sel) => { try { return doc.querySelectorAll(sel).length === 1; } catch { return false; } };
    if (el.id && uniq('#' + CSS.escape(el.id))) return '#' + CSS.escape(el.id);
    const parts = [];
    let cur = el;
    while (cur && cur.nodeType === 1 && cur !== doc.body && cur !== doc.documentElement) {
      if (cur.id && uniq('#' + CSS.escape(cur.id))) { parts.unshift('#' + CSS.escape(cur.id)); break; }
      let part = cur.tagName.toLowerCase();
      const cls = [...cur.classList].filter((c) => !/^(hb-|is-|active$|hover$|focus|selected$|open$)/.test(c)).slice(0, 2);
      if (cls.length) part += '.' + cls.map((c) => CSS.escape(c)).join('.');
      const parent = cur.parentElement;
      if (parent) {
        const same = [...parent.children].filter((c) => c.tagName === cur.tagName && cls.every((k) => c.classList.contains(k)));
        if (same.length > 1) part += `:nth-of-type(${[...parent.children].filter((c) => c.tagName === cur.tagName).indexOf(cur) + 1})`;
      }
      parts.unshift(part);
      if (uniq(parts.join(' > '))) break;
      cur = parent;
    }
    return parts.join(' > ');
  }
  function describe(doc, el, px, py) {
    const w = doc.defaultView;
    const d = DEV[S.device];
    const sel = cssPath(doc, el);
    const r = el.getBoundingClientRect();
    const text = norm(el.innerText || el.textContent || el.value || el.getAttribute('aria-label') || el.alt || '');
    const tag = el.tagName.toLowerCase() + (el.id ? '#' + el.id : '');
    return {
      locator: sel ? 'css:' + sel : `xy:${fmt2(px / d.w)},${fmt2(py / d.h)}`,
      anchor: {
        x: px / d.w, y: py / d.h, selector: sel || null, device: S.device, shell: S.shell,
        scrollX: w.scrollX, scrollY: w.scrollY, docX: px + w.scrollX, docY: py + w.scrollY,
        ox: r.width ? (px - r.left) / r.width : 0, oy: r.height ? (py - r.top) / r.height : 0,
      },
      excerpt: text ? (text.length > 100 ? text.slice(0, 100) + '…' : text) : `<${tag}>`,
    };
  }
  function wireCapture(m) {
    let st = null;
    const toCss = (e) => { const r = m.viewport.getBoundingClientRect(); return [(e.clientX - r.left) / scale, (e.clientY - r.top) / scale]; };
    m.capture.addEventListener('pointerdown', (e) => {
      if (e.button !== 0) return;
      st = { p: toCss(e) };
      m.capture.setPointerCapture(e.pointerId);
    });
    m.capture.addEventListener('pointermove', (e) => {
      if (!st) return;
      const [x, y] = toCss(e), [x0, y0] = st.p;
      if (Math.abs(x - x0) + Math.abs(y - y0) < 6 / scale) return;
      st.moved = true;
      Object.assign(m.rubber.style, { display: 'block', left: Math.min(x, x0) + 'px', top: Math.min(y, y0) + 'px', width: Math.abs(x - x0) + 'px', height: Math.abs(y - y0) + 'px' });
    });
    m.capture.addEventListener('pointerup', (e) => {
      if (!st) return;
      const s0 = st; st = null;
      m.rubber.style.display = 'none';
      const d = DEV[S.device];
      const [x1, y1] = toCss(e), [x0, y0] = s0.p;
      const doc = frameDoc(M.cur), w = frameWin(M.cur);
      if (!s0.moved) {
        const px = clamp(x1, 0, d.w), py = clamp(y1, 0, d.h);
        let p;
        const el = doc && doc.elementFromPoint(px, py);
        if (el && el !== doc.documentElement) p = describe(doc, el, px, py);
        else p = { locator: `xy:${fmt2(px / d.w)},${fmt2(py / d.h)}`, anchor: { x: px / d.w, y: py / d.h, selector: null, device: S.device, shell: S.shell }, excerpt: D && D.sameOrigin ? '' : '（跨域页面，只记录坐标）' };
        HBLens.point(p);
        return;
      }
      const a = [clamp(Math.min(x0, x1), 0, d.w), clamp(Math.min(y0, y1), 0, d.h), clamp(Math.max(x0, x1), 0, d.w), clamp(Math.max(y0, y1), 0, d.h)];
      const sx = w ? (() => { try { return w.scrollX; } catch { return 0; } })() : 0, sy = w ? (() => { try { return w.scrollY; } catch { return 0; } })() : 0;
      let ex = '';
      if (doc) {
        const el = doc.elementFromPoint((a[0] + a[2]) / 2, (a[1] + a[3]) / 2);
        if (el) ex = norm(el.innerText || el.textContent).slice(0, 100);
      }
      HBLens.point({
        locator: `rect:${fmt2(a[0] / d.w)},${fmt2(a[1] / d.h)},${fmt2(a[2] / d.w)},${fmt2(a[3] / d.h)}`,
        anchor: { x: a[0] / d.w, y: a[1] / d.h, rect: [a[0] / d.w, a[1] / d.h, a[2] / d.w, a[3] / d.h], device: S.device, shell: S.shell, scrollX: sx, scrollY: sy, docRect: [a[0] + sx, a[1] + sy, a[2] + sx, a[3] + sy] },
        excerpt: ex || `${Math.round(a[2] - a[0])}×${Math.round(a[3] - a[1])} 区域`,
      });
    });
  }

  // ---------------------------------------------------------------------------------------------- diff
  const SKIP = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'LINK', 'META', 'BASE', 'TITLE']);
  const LEAF = new Set(['SVG', 'svg', 'SELECT', 'TEXTAREA', 'CANVAS', 'VIDEO', 'AUDIO', 'IFRAME', 'PICTURE', 'MATH']);
  const ATTRS = ['src', 'href', 'value', 'type', 'disabled', 'checked', 'selected', 'placeholder', 'alt', 'title', 'role', 'name', 'for', 'style', 'colspan', 'rowspan'];
  function elems(doc) {
    const out = [];
    const walk = (el, path, depth) => {
      let i = 0;
      for (const c of el.children) {
        const p = path.concat(i++);
        if (SKIP.has(c.tagName)) continue;
        const own = norm([...c.childNodes].filter((n) => n.nodeType === 3).map((n) => n.nodeValue).join(' '));
        const attrs = ATTRS.concat([...c.attributes].map((a) => a.name).filter((n) => n.startsWith('aria-') || n.startsWith('data-')))
          .filter((n, k, arr) => arr.indexOf(n) === k && c.hasAttribute(n)).map((n) => `${n}=${c.getAttribute(n)}`).join(' ');
        const key = c.tagName + (c.id ? '#' + c.id : '') + (c.classList.length ? '.' + [...c.classList].join('.') : '');
        const item = { path: p, key, sig: own + '␟' + attrs, own, tag: c.tagName.toLowerCase(), id: c.id, cls: [...c.classList], parentIdx: null, src: c };
        out.push(item);
        item.idx = out.length - 1;
        item.depth = depth;
        if (!LEAF.has(c.tagName) && depth < 60) {
          const start = out.length;
          walk(c, p, depth + 1);
          for (let k = start; k < out.length; k++) if (out[k].parentIdx == null) out[k].parentIdx = item.idx;
        }
      }
    };
    walk(doc.body, [], 0);
    return out;
  }
  function myers(A, B) {
    let s = 0;
    while (s < A.length && s < B.length && A[s] === B[s]) s++;
    let ea = A.length, eb = B.length;
    while (ea > s && eb > s && A[ea - 1] === B[eb - 1]) { ea--; eb--; }
    const a = A.slice(s, ea), b = B.slice(s, eb), N = a.length, Mx = b.length, MAX = N + Mx;
    const ops = [];
    for (let i = 0; i < s; i++) ops.push({ t: 'eq', a: i, b: i });
    const mid = [];
    if (!N) for (let j = 0; j < Mx; j++) mid.push({ t: 'add', b: s + j });
    else if (!Mx) for (let i = 0; i < N; i++) mid.push({ t: 'del', a: s + i });
    else {
      const off = MAX + 1, V = new Int32Array(2 * MAX + 3), trace = [];
      let found = false;
      for (let d = 0; d <= MAX && !found && d <= 2500; d++) {
        trace.push(V.slice(off - d - 1, off + d + 2));
        for (let k = -d; k <= d; k += 2) {
          let x = k === -d || (k !== d && V[off + k - 1] < V[off + k + 1]) ? V[off + k + 1] : V[off + k - 1] + 1;
          let y = x - k;
          while (x < N && y < Mx && a[x] === b[y]) { x++; y++; }
          V[off + k] = x;
          if (x >= N && y >= Mx) { found = true; break; }
        }
      }
      if (!found) {
        for (let i = 0; i < N; i++) mid.push({ t: 'del', a: s + i });
        for (let j = 0; j < Mx; j++) mid.push({ t: 'add', b: s + j });
      } else {
        let x = N, y = Mx;
        for (let d = trace.length - 1; d >= 0; d--) {
          const v = trace[d], o = d + 1, k = x - y, get = (kk) => v[o + kk];
          const pk = k === -d || (k !== d && get(k - 1) < get(k + 1)) ? k + 1 : k - 1;
          const px = d === 0 ? 0 : get(pk), py = px - pk;
          while (x > px && y > py) { mid.push({ t: 'eq', a: s + x - 1, b: s + y - 1 }); x--; y--; }
          if (d > 0) mid.push(x === px ? { t: 'add', b: s + y - 1 } : { t: 'del', a: s + x - 1 });
          x = px; y = py;
        }
        mid.reverse();
      }
    }
    ops.push(...mid);
    for (let i = 0; i < A.length - ea; i++) ops.push({ t: 'eq', a: ea + i, b: eb + i });
    return ops;
  }
  async function computeDiff(curUrl, prevUrl) {
    const [ct, pt] = await Promise.all([HBLens.fetchText(curUrl), HBLens.fetchText(prevUrl)]);
    const P = new DOMParser();
    const cd = P.parseFromString(ct, 'text/html'), pd = P.parseFromString(pt, 'text/html');
    const C = elems(cd), Pv = elems(pd);
    const ops = myers(Pv.map((e) => e.key), C.map((e) => e.key));
    const state = new Array(C.length).fill(null), gone = new Array(Pv.length).fill(false);
    let i = 0;
    while (i < ops.length) {
      if (ops[i].t === 'eq') { const o = ops[i]; if (Pv[o.a].sig !== C[o.b].sig) state[o.b] = { k: 'c', old: Pv[o.a] }; i++; continue; }
      const dels = [], adds = [];
      while (i < ops.length && ops[i].t !== 'eq') { (ops[i].t === 'del' ? dels : adds).push(ops[i]); i++; }
      let from = 0;
      const pairedA = new Set();
      for (const d of dels) {
        const k = adds.findIndex((a, j) => j >= from && !pairedA.has(j) && C[a.b].tag === Pv[d.a].tag);
        if (k >= 0 && k < from + 3) { pairedA.add(k); from = k + 1; state[adds[k].b] = { k: 'c', old: Pv[d.a], restyled: true }; }
        else gone[d.a] = true;
      }
      adds.forEach((a, j) => { if (!pairedA.has(j)) state[a.b] = { k: 'a' }; });
    }
    // only the outermost added / removed element counts (a new <table> is one addition, not 40)
    const marks = [];
    C.forEach((e, k) => {
      const s = state[k];
      if (!s) return;
      if (s.k === 'a' && e.parentIdx != null && state[e.parentIdx] && state[e.parentIdx].k === 'a') return;
      marks.push({ item: e, kind: s.k, old: s.old, restyled: s.restyled });
    });
    const removed = Pv.filter((e, k) => gone[k] && !(e.parentIdx != null && gone[e.parentIdx]));
    // linked stylesheets / scripts that changed
    const resources = [];
    const refs = (doc, base) => [...doc.querySelectorAll('link[rel~="stylesheet"][href], script[src]')].map((n) => ({ ref: n.getAttribute('href') || n.getAttribute('src'), url: new URL(n.getAttribute('href') || n.getAttribute('src'), base).href }));
    const cr = refs(cd, curUrl), pr = refs(pd, prevUrl);
    await Promise.all(cr.map(async (r) => {
      const p = pr.find((q) => q.ref === r.ref);
      if (!p) { resources.push({ file: r.ref, kind: 'added' }); return; }
      try {
        const [a, b] = await Promise.all([HBLens.fetchText(bust(r.url, D && D.step)), HBLens.fetchText(bust(p.url, D && D.prevStep))]);
        if (a !== b) resources.push({ file: r.ref, kind: 'changed', delta: a.length - b.length });
      } catch (e) { console.warn('[desktop-web] resource', r.ref, e); }
    }));
    pr.forEach((p) => { if (!cr.find((r) => r.ref === p.ref)) resources.push({ file: p.ref, kind: 'removed' }); });
    return { marks, removed, resources, elements: C.length };
  }
  function liveEl(doc, item) {
    if (!doc) return null;
    if (item.id) { const e = doc.getElementById(item.id); if (e) return e; }
    let el = doc.body;
    for (const i of item.path) { el = el && el.children[i]; if (!el) return null; }
    return el && el.tagName.toLowerCase() === item.tag ? el : null;
  }

  // ---------------------------------------------------------------------------------------------- overlays
  function redraw() { drawBoxes(); drawPins(); }
  function drawBoxes() {
    if (!M) return;
    M.boxes.innerHTML = '';
    if (!D || !D.marks || !S.hl || (S.cmp && S.cmpMode === 'slider')) return;
    const doc = frameDoc(M.cur);
    if (!doc) return;
    D.marks.forEach((mk, i) => {
      const el = liveEl(doc, mk.item);
      if (!el) return;
      const r = el.getBoundingClientRect();
      if (r.width < 1 || r.height < 1) return;
      const b = document.createElement('div');
      b.className = 'dw-box ' + mk.kind + (i === S.nav ? ' cur' : '') + (r.height < 34 || r.width < 90 ? ' small' : '');
      Object.assign(b.style, { left: r.left - 3 + 'px', top: r.top - 3 + 'px', width: r.width + 6 + 'px', height: r.height + 6 + 'px' });
      const lbl = mk.kind === 'a' ? '新增' : mk.restyled ? '改样式' : '修改';
      b.innerHTML = `<em>${lbl}</em>`;
      b.title = mk.kind === 'c' && mk.old ? `原文：${mk.old.own || '（无文字）'}` : '本步新增';
      mk.box = b;
      M.boxes.appendChild(b);
    });
  }
  function pinPos(a, doc, w) {
    const an = a.anchor || {};
    const d = DEV[S.device];
    if (doc && an.selector) {
      try {
        const el = doc.querySelector(an.selector);
        if (el) { const r = el.getBoundingClientRect(); return { x: r.left + clamp(an.ox || 0, 0, 1) * r.width, y: r.top + clamp(an.oy || 0, 0, 1) * r.height, el }; }
      } catch { /* bad selector */ }
    }
    let sx = 0, sy = 0;
    try { sx = w ? w.scrollX : 0; sy = w ? w.scrollY : 0; } catch { /* cross-origin */ }
    if (an.docRect) return { x: an.docRect[0] - sx, y: an.docRect[1] - sy, rect: [an.docRect[0] - sx, an.docRect[1] - sy, an.docRect[2] - sx, an.docRect[3] - sy] };
    if (an.docX != null && an.device === S.device) return { x: an.docX - sx, y: an.docY - sy };
    const m = /^xy:([\d.]+),([\d.]+)$/.exec(a.locator || '');
    const x = an.x != null ? an.x : m ? +m[1] : null, y = an.y != null ? an.y : m ? +m[2] : null;
    return x == null ? null : { x: x * d.w, y: y * d.h };
  }
  function drawPins() {
    if (!M) return;
    M.pins.innerHTML = '';
    const doc = frameDoc(M.cur), w = frameWin(M.cur);
    HBLens.annotations.forEach((a, i) => {
      const p = pinPos(a, doc, w);
      if (!p) return;
      if (p.rect) {
        const r = document.createElement('div');
        r.className = 'dw-prect';
        Object.assign(r.style, { left: p.rect[0] + 'px', top: p.rect[1] + 'px', width: p.rect[2] - p.rect[0] + 'px', height: p.rect[3] - p.rect[1] + 'px' });
        M.pins.appendChild(r);
      }
      const pin = document.createElement('div');
      pin.className = 'hb-pin';
      pin.dataset.state = a.state || 'open';
      pin.dataset.id = a.id || '';
      pin.style.left = p.x + 'px'; pin.style.top = p.y + 'px';
      pin.title = a.locator + (a.note ? '\n' + a.note : '');
      pin.innerHTML = `<span>${i + 1}</span>`;
      M.pins.appendChild(pin);
    });
  }
  function flashRect(el) {
    const r = el.getBoundingClientRect();
    const b = document.createElement('div');
    b.className = 'dw-hlbox';
    Object.assign(b.style, { left: r.left - 4 + 'px', top: r.top - 4 + 'px', width: r.width + 8 + 'px', height: r.height + 8 + 'px' });
    M.boxes.appendChild(b);
    setTimeout(() => b.remove(), 1500);
  }
  function navStep(dir) {
    if (!D || !D.marks || !D.marks.length) return;
    const n = D.marks.length;
    S.nav = S.nav < 0 ? (dir > 0 ? 0 : n - 1) : (S.nav + dir + n) % n;
    const doc = frameDoc(M.cur);
    const el = liveEl(doc, D.marks[S.nav].item);
    if (el) el.scrollIntoView({ block: 'center', inline: 'nearest' });
    setTimeout(() => { drawBoxes(); const b = D.marks[S.nav].box; if (b) { b.classList.remove('flash'); void b.offsetWidth; b.classList.add('flash'); } }, 60);
    $('chg').title = `第 ${S.nav + 1} / ${n} 处`;
  }

  // ---------------------------------------------------------------------------------------------- state & controls
  function persist() {
    const pos = M && M.cur ? scrollOf(M.cur) : { x: 0, y: 0 };
    HBLens.setState({ shell: S.shell, device: S.device, cmp: S.cmp, cmpMode: S.cmpMode, split: S.split, hl: S.hl, scrollX: pos.x, scrollY: pos.y });
  }
  for (const b of $('shells').children) b.onclick = () => { S.shell = b.dataset.shell; layout(); persist(); };
  for (const b of $('devices').children) b.onclick = () => { S.device = b.dataset.device; layout(); setTimeout(redraw, 120); persist(); };
  for (const b of $('cmp-modes').children) b.onclick = () => { S.cmpMode = b.dataset.cmp; ensureCompare().then(() => { layout(); persist(); }); };
  $('cmp-btn').onclick = () => { S.cmp = !S.cmp; ensureCompare().then(() => { layout(); persist(); }); };
  $('hl-btn').onclick = () => { S.hl = !S.hl; layout(); persist(); };
  $('prev-chg').onclick = () => navStep(-1);
  $('next-chg').onclick = () => navStep(1);
  $('reload-btn').onclick = () => { if (HBLens.current) reloadMain(HBLens.current, true); };
  window.addEventListener('resize', () => layout());
  window.addEventListener('keydown', (e) => { if (e.key === 'F7') { navStep(e.shiftKey ? -1 : 1); e.preventDefault(); } });

  /** Make sure the previous version is loaded where the current compare mode needs it. */
  async function ensureCompare() {
    if (!S.cmp || !D || !D.prevUrl) return;
    if (S.cmpMode === 'side') {
      if (!MP) { MP = buildMachine('prev'); $('row').insertBefore(MP.scaler, M.scaler); }
      styleMachine(MP);
      if (MP.loadedUrl !== D.prevUrl) {
        MP.loadedUrl = D.prevUrl;
        const fr = await loadFrame(MP, D.prevUrl, '');
        if (MP.cur) MP.cur.remove();
        fr.classList.remove('next'); fr.classList.add('cur');
        MP.cur = fr;
        await restoreScroll(fr, scrollOf(M.cur));
      }
    } else if (M.underUrl !== D.prevUrl) {
      M.underUrl = D.prevUrl;
      const fr = await loadFrame(M, D.prevUrl, 'prevf');
      if (M.under) M.under.remove();
      fr.classList.remove('next');
      M.under = fr;
      await restoreScroll(fr, scrollOf(M.cur));
    }
  }

  async function reloadMain(msg, manual) {
    const my = ++loadToken;
    const t = msg.target || {};
    const stepN = msg.step ? msg.step.n : null;
    const curUrl = bust(t.url, manual ? Date.now() : stepN);
    const prevUrl = msg.prev ? bust(msg.prev.url, msg.prev.step) : null;
    const keep = M && M.cur ? scrollOf(M.cur) : null;
    const st = msg.state || {};
    const fr = await loadFrame(M, curUrl, '');
    if (my !== loadToken) { fr.remove(); return null; }
    const doc = frameDoc(fr);
    await restoreScroll(fr, keep || (st.scrollY != null ? { x: st.scrollX || 0, y: st.scrollY } : null));
    const old = M.cur;
    fr.classList.remove('next'); fr.classList.add('cur');
    M.cur = fr;
    if (old) old.remove();
    hookFrame(fr);
    const sameOrigin = !!doc;
    let title = '';
    try { title = doc ? doc.title : ''; } catch { /* ignore */ }
    if (!title) { try { title = new URL(t.url, location.href).hostname || t.name; } catch { title = t.name || ''; } }
    D = Object.assign(D || {}, {
      target: t, step: stepN, prevStep: msg.prev ? msg.prev.step : null, curUrl, prevUrl, sameOrigin, title,
      shownUrl: t.kind === 'url' ? t.url : (t.path ? 'file:///' + String(t.path).replace(/\\/g, '/').replace(/^\/+/, '') : t.url),
      prevShown: msg.prev ? (() => { try { const u = new URL(msg.prev.url, location.href); return u.origin === location.origin ? decodeURIComponent(u.pathname) : u.href; } catch { return msg.prev.url; } })() : '',
      marks: null, removed: [], resources: [],
    });
    root.toggleAttribute('data-prev', !!prevUrl);
    let diff = null;
    if (prevUrl && sameOrigin) {
      try { diff = await computeDiff(curUrl, prevUrl); } catch (e) { console.warn('[desktop-web] diff failed', e); }
    }
    if (my !== loadToken) return null;
    if (diff) Object.assign(D, diff);
    S.nav = -1;
    const ch = diff ? { added: diff.marks.filter((m) => m.kind === 'a').length, changed: diff.marks.filter((m) => m.kind === 'c').length, removed: diff.removed.length } : null;
    D.ch = ch;
    root.toggleAttribute('data-nochg', !ch);
    if (ch) {
      $('chg').innerHTML = `<span class="a">＋${ch.added}</span><span class="c">～${ch.changed}</span><span class="r">－${ch.removed}</span>`;
      $('chg').title = '元素级变动（新增 / 修改 / 删除）' + (diff.removed.length ? '\n已删除：' + diff.removed.slice(0, 12).map((e) => `<${e.tag}${e.id ? '#' + e.id : ''}> ${e.own.slice(0, 30)}`).join('\n') : '');
      const rs = diff.resources;
      $('res').textContent = rs.length ? `${rs.map((r) => r.file.split('/').pop()).join(' · ')} 已改` : '';
      $('res').title = rs.map((r) => `${r.file}：${{ changed: '内容已修改', added: '新引用', removed: '已移除引用' }[r.kind]}${r.delta ? `（${r.delta > 0 ? '+' : ''}${r.delta} 字符）` : ''}`).join('\n');
      $('prev-chg').disabled = $('next-chg').disabled = !diff.marks.length;
    } else $('res').textContent = '';
    if (S.cmp) await ensureCompare();
    layout();
    return {
      device: S.device, shell: S.shell, width: DEV[S.device].w, height: DEV[S.device].h, scale: +scale.toFixed(3),
      sameOrigin, title, timedOut: !!fr.timedOut, elements: diff ? diff.elements : (doc ? doc.body.getElementsByTagName('*').length : 0),
      changes: ch || { added: 0, changed: 0, removed: 0 }, resources: diff ? diff.resources : [], removedElements: diff ? diff.removed.length : 0,
    };
  }

  HBLens.onLoad(async (msg) => {
    const t = msg.target || {};
    $('title').textContent = t.name || t.url || '—';
    $('title').title = t.path || t.url || '';
    $('step').textContent = msg.step && msg.step.n != null ? `第 ${msg.step.n} 步` : '';
    if (!M) {
      const st = msg.state || {};
      for (const k of ['shell', 'device', 'cmp', 'cmpMode', 'split', 'hl']) if (st[k] != null) S[k] = st[k];
      if (!DEV[S.device]) S.device = 'desktop';
      M = buildMachine('main');
      $('row').appendChild(M.scaler);
      layout();
    }
    if (!t.url) throw new Error('目标没有 URL');
    showMsg('');
    if (!msg.prev) { S.cmp = S.cmp && false; if (MP) { MP.scaler.remove(); MP = null; } if (M.under) { M.under.remove(); M.under = null; M.underUrl = null; } }
    return reloadMain(msg, false);
  });
  HBLens.onAnnotations(() => drawPins());
  HBLens.onFocus(async (m) => {
    if (!M || !M.cur) return;
    const an = m.anchor || {};
    if (an.device && DEV[an.device] && an.device !== S.device) { S.device = an.device; layout(); await sleep(150); }
    const doc = frameDoc(M.cur), w = frameWin(M.cur);
    let el = null;
    if (doc && an.selector) { try { el = doc.querySelector(an.selector); } catch { el = null; } }
    if (!el && doc && /^css:/.test(m.locator || '')) { try { el = doc.querySelector(m.locator.slice(4)); } catch { el = null; } }
    if (el) el.scrollIntoView({ block: 'center', inline: 'nearest' });
    else if (w && an.docY != null) { try { w.scrollTo(0, Math.max(0, an.docY - DEV[S.device].h / 2)); } catch { /* cross-origin */ } }
    await sleep(80);
    redraw();
    if (el) flashRect(el);
    const ann = HBLens.annotations.find((a) => a.locator === m.locator);
    const pin = ann && M.pins.querySelector(`.hb-pin[data-id="${CSS.escape(ann.id || '')}"]`);
    if (pin) { pin.classList.remove('hb-flash'); void pin.offsetWidth; pin.classList.add('hb-flash'); }
  });
})();
