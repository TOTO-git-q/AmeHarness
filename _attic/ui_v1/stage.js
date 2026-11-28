// Right column · the stage: Lens container (host side of ARCHITECTURE.md §5), annotation basket, step timeline.
import { h, fill, swap, seatStyle, guard, toast, popover, closePopovers, armed, basename, dirname, fmtBytes, fmtTime } from './util.js';
import { refLabel } from './entry.js';

/** Tokens forwarded to lenses so their chrome matches the workbench (names from lenses/_sdk/lens.css). */
const HB_TOKENS = ['--hb-bg', '--hb-surface', '--hb-surface-2', '--hb-border', '--hb-text', '--hb-muted', '--hb-accent',
  '--hb-added', '--hb-added-bg', '--hb-changed', '--hb-changed-bg', '--hb-removed', '--hb-removed-bg', '--hb-pin',
  '--hb-font', '--hb-mono', '--hb-radius'];

const MIME = {
  html: 'text/html', htm: 'text/html', css: 'text/css', js: 'text/javascript', mjs: 'text/javascript', json: 'application/json',
  md: 'text/markdown', txt: 'text/plain', csv: 'text/csv', tsv: 'text/tab-separated-values', xml: 'application/xml', svg: 'image/svg+xml',
  png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', gif: 'image/gif', webp: 'image/webp', pdf: 'application/pdf',
  docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  xlsx: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  pptx: 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
  glb: 'model/gltf-binary', gltf: 'model/gltf+json', obj: 'model/obj', stl: 'model/stl', mp4: 'video/mp4', webm: 'video/webm', mp3: 'audio/mpeg', wav: 'audio/wav',
  py: 'text/x-python', ts: 'text/typescript', yaml: 'text/yaml', yml: 'text/yaml', toml: 'text/toml', sh: 'text/x-shellscript',
};

/* ---------------------------------------------------------------- target + lens matching (generic, §5) */
const normPath = (p) => String(p || '').replace(/\\/g, '/');
const pathKey = (p) => { const s = normPath(p); return /^[a-z]:\//i.test(s) ? s.toLowerCase() : s; };
export const samePath = (a, b) => a != null && b != null && pathKey(a) === pathKey(b);
const isUrl = (s) => /^[a-z][a-z0-9+.-]*:\/\//i.test(String(s || ''));

export function normTarget(t) {
  if (!t) return null;
  if (typeof t === 'string') t = isUrl(t) ? { kind: 'url', url: t } : { kind: 'file', path: t };
  const kind = t.kind === 'url' || (!t.path && t.url && isUrl(t.url)) ? 'url' : 'file';
  const path = kind === 'file' ? normPath(t.path) : null;
  const src = kind === 'url' ? t.url : null;
  const name = t.name || basename(kind === 'file' ? path : String(src).split(/[?#]/)[0]) || src;
  const dot = name.lastIndexOf('.');
  const ext = (t.ext || (dot > 0 ? name.slice(dot) : '')).toLowerCase();
  return { kind, path, src, name, ext, size: t.size ?? null, mtime: t.mtime ?? null, kernelUrl: kind === 'file' ? t.url || null : null, key: kind === 'file' ? 'f:' + pathKey(path) : 'u:' + src, raw: t };
}

const reCache = new Map();
function wildRe(pat, glob) {
  const k = (glob ? 'g:' : 'w:') + pat;
  if (reCache.has(k)) return reCache.get(k);
  let src = '';
  const s = String(pat);
  for (let i = 0; i < s.length; i++) {
    const c = s[i];
    if (c === '*') {
      if (glob && s[i + 1] === '*') { i++; if (s[i + 1] === '/') { i++; src += '(?:.*/)?'; } else src += '.*'; }
      else src += glob ? '[^/]*' : '.*';
    } else if (c === '?') src += glob ? '[^/]' : '.';
    else src += c.replace(/[.+^${}()|[\]\\]/g, '\\$&');
  }
  const re = new RegExp('^' + src + '$', 'i');
  reCache.set(k, re);
  return re;
}
function mimeOf(t) { return MIME[t.ext.replace(/^\./, '')] || ''; }
/** Score a lens against a target: null = no match; otherwise [priority, specificity]. */
function lensScore(lens, t) {
  const m = lens.match || {};
  let spec = -1;
  if (t.kind === 'file') {
    const name = t.name.toLowerCase();
    for (const e of m.ext || []) { const x = String(e).toLowerCase(); if (name.endsWith(x.startsWith('.') ? x : '.' + x)) spec = Math.max(spec, x.length + 10); }
    for (const g of m.glob || []) if (wildRe(g, true).test(t.path) || wildRe(g, true).test(t.name)) spec = Math.max(spec, 1);
  } else {
    for (const u of m.url || []) if (wildRe(u, false).test(t.src)) spec = Math.max(spec, 1);
  }
  const mt = mimeOf(t);
  if (mt) for (const mm of m.mime || []) { const x = String(mm).toLowerCase(); if (x === mt || (x.endsWith('/*') && mt.startsWith(x.slice(0, -1)))) spec = Math.max(spec, 2); }
  return spec < 0 ? null : [Number(lens.priority) || 0, spec];
}
export function candidates(lenses, t) {
  if (!t) return [];
  return lenses.map((l) => ({ lens: l, score: lensScore(l, t) })).filter((x) => x.score)
    .sort((a, b) => b.score[0] - a.score[0] || b.score[1] - a.score[1] || String(a.lens.id).localeCompare(b.lens.id))
    .map((x) => x.lens);
}

/** Step labels often embed absolute paths (tool text); show basenames in the 116px cell, full text in the tooltip. */
const shortLabel = (l) => String(l || '').replace(/(?:[A-Za-z]:)?(?:[\/][^\s\/"']+)+[\/]([^\s\/"']+)/g, '$1').trim();

/* ---------------------------------------------------------------- stage */
export function initStage(root, store) {
  const api = store.api;
  const P = store.params;
  const S = {
    target: null, viewStep: null, lensPick: new Map(), annotate: P.get('annotate') === '1', follow: P.get('follow') !== '0',
    basket: [], states: loadStates(), selection: null, frame: null, lastLoad: null, loadSeq: 0, rendered: null,
    pendingFocus: null, readyReported: false, noteQueue: [], basketSeq: 0, info: null,
  };
  if (P.get('lens')) S.forceLens = P.get('lens');

  /* ---------- DOM */
  const targetBtn = h('button.tb-target', { title: '换目标（/targets）' });
  const lensBtn = h('button.tb-lens', { title: '换插件' });
  const annotateBtn = h('button.tb-toggle', { title: '批注模式：开时点击/框选作品即批注' }, h('i.tb-dot'), '批注');
  const followBtn = h('button.tb-toggle', { title: '有新 step 改了有插件可看的文件时自动切过去' }, h('i.tb-dot'), '跟随最新');
  const stepBadge = h('div.tb-step');
  const infoEl = h('span.tb-info.mono');
  const toolbar = h('div.stage-bar', targetBtn, lensBtn, h('span.tb-sep'), annotateBtn, followBtn, h('span.grow'), infoEl, stepBadge);
  const frameHost = h('div.frame-host');
  const loadingBar = h('div.load-bar');
  const overlay = h('div.stage-overlay');
  const selBar = h('div.sel-bar', { hidden: true });
  const notePop = h('div.note-pop', { hidden: true });
  const view = h('div.stage-view', frameHost, loadingBar, overlay, selBar, notePop);
  const basketEl = h('div.basket');
  const tlEl = h('div.timeline');
  root.append(h('div.col-head.stage-head', h('span.col-title', '舞台'), h('span.col-tag', 'STAGE'), h('span.grow'), h('span.stage-path.mono')), toolbar, view, basketEl, tlEl);
  const stagePath = root.querySelector('.stage-path');

  /* ---------- helpers */
  const lensList = () => store.lenses.list || [];
  const lensById = (id) => lensList().find((l) => l.id === id) || null;
  const headStep = () => store.steps[store.steps.length - 1] || null;
  const touching = (t) => (t && t.kind === 'file' ? store.steps.filter((s) => (s.files || []).some((f) => samePath(f.path, t.path))) : []);
  function currentLens() {
    if (!S.target) return null;
    const pick = S.lensPick.get(S.target.key) || S.forceLens;
    if (pick && lensById(pick)) return lensById(pick);
    return candidates(lensList(), S.target)[0] || null;
  }
  function tokens() {
    const cs = getComputedStyle(document.documentElement);
    const out = {};
    for (const k of HB_TOKENS) { const v = cs.getPropertyValue(k).trim(); if (v) out[k] = v; }
    return out;
  }
  function loadStates() { try { return new Map(JSON.parse(sessionStorage.getItem('hb.stage.states') || '[]')); } catch { return new Map(); } }
  function saveStates() { try { sessionStorage.setItem('hb.stage.states', JSON.stringify([...S.states].slice(-60))); } catch {} }
  const stateKey = () => `${store.api.sid}|${S.target?.key}|${S.frame?.lensId}`;

  /* ---------- annotations shown on the artefact: sent notes + draft basket */
  function annotationsFor() {
    const t = S.target; const lid = S.frame?.lensId;
    if (!t) return [];
    // Drafts first so the lens's pin numbers match the basket's 1..n; sent notes follow.
    const out = [];
    for (const b of S.basket) if (b.key === t.key && (!b.lens || b.lens === lid)) out.push({ id: b.id, locator: b.locator, anchor: b.anchor, note: b.note, from: 'you', state: 'draft' });
    for (const n of store.notes) {
      (n.refs || []).forEach((r, i) => {
        const rp = r.path || r.url;
        const hit = t.kind === 'file' ? samePath(rp, t.path) : rp === t.src;
        if (!hit || (r.lens && lid && r.lens !== lid)) return;
        out.push({ id: `n${n.seq}.${i}`, locator: r.locator, anchor: r.anchor ?? null, note: r.note || r.excerpt || n.text, from: n.from, state: n.state === 'resolved' ? 'resolved' : 'open' });
      });
    }
    return out;
  }
  function pushAnnotations() { send({ type: 'stage:annotations', annotations: annotationsFor() }); }

  /* ---------- iframe */
  const sig = (l) => JSON.stringify({ ...l, base: l.base, origin: l.origin });
  function mount(lens) {
    if (S.frame && S.frame.lensId === lens.id && S.frame.sig === sig(lens)) return;
    if (S.frame) { S.frame.el.remove(); }
    const src = `${lens.base}${lens.entry || 'view.html'}?lens=${encodeURIComponent(lens.id)}`;
    const el = h('iframe.lens-frame', { src, title: lens.name || lens.id, allow: 'fullscreen; clipboard-read; clipboard-write' });
    S.frame = { el, lensId: lens.id, sig: sig(lens), ready: false };
    S.rendered = null;
    fill(frameHost, el);
    showOverlay('mount', `正在挂载插件 ${lens.name || lens.id}…`);
    clearTimeout(S.mountTimer);
    S.mountTimer = setTimeout(() => { if (S.frame && S.frame.el === el && !S.frame.ready) { showOverlay('error', `插件 ${lens.id} 15 秒内没有发出 stage:ready`); report(false, `lens ${lens.id} never sent stage:ready`); } }, 15000);
  }
  function send(msg) {
    if (!S.frame || !S.frame.ready || !S.frame.el.contentWindow) return false;
    S.frame.el.contentWindow.postMessage({ hb: 1, ...msg }, '*');
    return true;
  }

  function buildLoad() {
    const t = S.target;
    const head = headStep();
    const at = S.viewStep ?? (head ? head.n : null);
    const stepObj = at == null ? null : store.steps.find((s) => s.n === at) || null;
    let url, prev = null, size = t.size, mtime = t.mtime;
    if (t.kind === 'file') {
      const tch = touching(t);
      const cur = [...tch].reverse().find((s) => at == null || s.n <= at) || null;
      const curFile = cur && cur.files.find((f) => samePath(f.path, t.path));
      url = S.viewStep == null ? t.kernelUrl || api.fsUrl(t.path, 'live') : api.fsUrl(t.path, S.viewStep);
      if (cur) {
        // previous *different* version: skip deletions and snapshots with identical content (e.g. a restore)
        const before = [...tch].reverse().find((s) => {
          const f = s.files.find((x) => samePath(x.path, t.path));
          return s.n < cur.n && f && f.change !== 'D' && !(f.sha && curFile?.sha && f.sha === curFile.sha);
        });
        if (before && curFile?.change !== 'A') prev = { url: api.fsUrl(t.path, before.n), step: before.n };
        if (curFile && curFile.size != null) size = curFile.size;
        if (S.viewStep != null) mtime = cur.ts;
      }
    } else url = t.src;
    const lid = S.frame?.lensId;
    return {
      type: 'stage:load',
      target: { kind: t.kind, path: t.path, name: t.name, ext: t.ext, url, size, mtime },
      step: { n: at, label: stepObj?.label || (at == null ? '实时' : ''), ts: stepObj?.ts || null, live: S.viewStep == null },
      prev,
      annotations: annotationsFor(),
      state: S.states.get(`${api.sid}|${t.key}|${lid}`) ?? null,
      mode: { annotate: S.annotate },
      theme: document.documentElement.dataset.theme || 'dark',
      tokens: tokens(),
    };
  }

  /** (Re)load the current target into the right lens. Rebuilds the iframe only when the lens changes. */
  function load() {
    paintBar();
    if (!S.target) {
      if (S.frame) { S.frame.el.remove(); S.frame = null; }
      showOverlay('empty', store.steps.length ? '在顶栏选一个目标来看。' : '还没有产物。席位改动的文件会自动快照，并在这里实时显示。');
      report(true, null);
      return;
    }
    const lens = currentLens();
    if (!lens) { showOverlay('error', `没有能打开 ${S.target.name} 的插件（连 fallback 都没有？检查 /api/lenses）`); report(false, 'no lens'); return; }
    mount(lens);
    if (!S.frame.ready) return; // stage:ready will call us back
    const msg = buildLoad();
    S.lastLoad = msg;
    S.loadSeq++;
    loadingBar.classList.add('on');
    clearTimeout(S.renderTimer);
    const mySeq = S.loadSeq;
    S.renderTimer = setTimeout(() => {
      if (mySeq === S.loadSeq && loadingBar.classList.contains('on')) { loadingBar.classList.remove('on'); toast(`插件 ${lens.id} 20 秒内没有回报 stage:rendered`, 'warn'); report(false, 'render timeout'); }
    }, 20000);
    send(msg);
    paintStagePath();
  }

  /* ---------- messages from the lens */
  window.addEventListener('message', (e) => {
    const m = e.data;
    if (!m || m.hb !== 1 || typeof m.type !== 'string' || !S.frame || e.source !== S.frame.el.contentWindow) return;
    switch (m.type) {
      case 'stage:ready':
        S.frame.ready = true; clearTimeout(S.mountTimer);
        load();
        break;
      case 'stage:rendered': {
        if (S.lastLoad && m.step != null && S.lastLoad.step.n != null && m.step !== S.lastLoad.step.n) break; // stale render
        loadingBar.classList.remove('on'); clearTimeout(S.renderTimer);
        S.rendered = m; S.info = m.info || null;
        if (m.ok === false) { showOverlay('error', `插件渲染失败：${m.error || '未知错误'}`, true); }
        else hideOverlay();
        paintInfo();
        if (S.pendingFocus) { send({ type: 'stage:focus', ...S.pendingFocus }); S.pendingFocus = null; }
        report(m.ok !== false, m.ok === false ? m.error || 'render failed' : null);
        break;
      }
      case 'stage:select':
        S.selection = m; paintSel(); break;
      case 'stage:annotate':
        if (m.note && String(m.note).trim()) addToBasket(m, String(m.note).trim());
        else { S.noteQueue.push(m); if (S.noteQueue.length === 1) askNote(); }
        break;
      case 'stage:state':
        if (S.target) { S.states.set(stateKey(), m.state); saveStates(); }
        break;
      default: break;
    }
  });

  function report(ok, error) {
    if (S.readyReported) return;
    S.readyReported = true;
    window.__HB_READY = { ok: !!ok, lens: S.frame?.lensId || null, step: S.lastLoad?.step?.n ?? null, error: error || null };
  }

  /* ---------- overlay / selection / note prompt */
  function showOverlay(kind, text, keepFrame) {
    overlay.className = `stage-overlay on ${kind}`;
    fill(overlay, h('div.ov-box', kind === 'mount' ? h('span.spinner') : null, h('span', text)));
    overlay.classList.toggle('see-through', !!keepFrame);
  }
  function hideOverlay() { overlay.className = 'stage-overlay'; }

  function paintSel() {
    const s = S.selection;
    if (!s) { selBar.hidden = true; return; }
    selBar.hidden = false;
    fill(selBar, 
      h('span.sel-k', '选中'), h('span.sel-loc.mono', s.locator || '?'),
      s.excerpt ? h('span.sel-ex', `「${String(s.excerpt).slice(0, 80)}」`) : null,
      h('span.grow'),
      h('button.mini.primary', { onclick: () => { S.noteQueue.push({ ...s, lens: S.frame?.lensId }); S.selection = null; paintSel(); askNote(); } }, '转为批注'),
      h('button.icon-btn', { title: '关闭', onclick: () => { S.selection = null; paintSel(); } }, '×'));
  }

  function askNote() {
    const m = S.noteQueue[0];
    if (!m) { notePop.hidden = true; return; }
    const inp = h('textarea.note-input', { rows: 2, placeholder: '这里要怎么改？回车加入批注篮，Esc 取消' });
    const done = (keep) => {
      const q = S.noteQueue.shift();
      if (keep && q) addToBasket(q, inp.value.trim());
      notePop.hidden = true;
      if (S.noteQueue.length) askNote();
    };
    inp.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); done(true); }
      if (e.key === 'Escape') { e.preventDefault(); done(false); }
    });
    notePop.hidden = false;
    fill(notePop, 
      h('div.np-head', h('span.np-pin'), h('span.mono.np-loc', m.locator || '?'), m.excerpt ? h('span.np-ex', `「${String(m.excerpt).slice(0, 60)}」`) : null,
        S.noteQueue.length > 1 ? h('span.muted', ` 还有 ${S.noteQueue.length - 1} 条`) : null),
      inp,
      h('div.np-foot', h('span.muted', `${S.target?.name || ''}${S.lastLoad?.step?.n != null ? ' · 第 ' + S.lastLoad.step.n + ' 步' : ''}`), h('span.grow'),
        h('button.mini.ghost', { onclick: () => done(false) }, '取消'), h('button.mini.primary', { onclick: () => done(true) }, '加入批注篮')));
    setTimeout(() => inp.focus(), 0);
  }

  function addToBasket(m, note) {
    const t = S.target;
    S.basket.push({
      id: `b${++S.basketSeq}`, key: t ? t.key : null, path: t ? (t.kind === 'file' ? t.path : t.src) : (m.target && (m.target.path || m.target.url)),
      name: t ? t.name : basename(m.target?.path || ''), step: m.step ?? S.lastLoad?.step?.n ?? null, lens: m.lens || S.frame?.lensId || null,
      locator: m.locator || '', anchor: m.anchor ?? null, excerpt: m.excerpt || '', note: note || '',
    });
    paintBasket(); pushAnnotations();
  }

  /* ---------- basket */
  const ui = { sendTo: null, runNow: true, editing: null };
  function defaultSendTo() {
    if (ui.sendTo && store.seat(ui.sendTo)) return ui.sendTo;
    const t = S.target;
    const last = t ? [...touching(t)].reverse().find((s) => s.seat && store.seat(s.seat)) : null;
    return last ? last.seat : store.selectedSeat || store.lead;
  }
  function paintBasket() {
    const items = S.basket;
    basketEl.classList.toggle('has', items.length > 0);
    if (!items.length) {
      fill(basketEl, h('div.basket-empty', h('span.b-ico'), h('span', S.annotate ? '批注模式已开：在作品上点击或框选，批注会收进这里。' : '批注篮是空的。开启「批注」后在作品上点击即可落钉。')));
      return;
    }
    const to = defaultSendTo();
    const seatSel = h('select.mini-select', { onchange: (e) => { ui.sendTo = e.target.value; paintBasket(); } }, store.seats.map((s) => h('option', { value: s.id, selected: s.id === to }, s.id)));
    const runChk = h('input', { type: 'checkbox', checked: ui.runNow, onchange: (e) => { ui.runNow = e.target.checked; } });
    const sendBtn = h('button.btn.primary.small', { onclick: () => sendBasket(seatSel.value, runChk.checked) }, `打回给 ${to || '…'}`);
    seatSel.addEventListener('change', () => { sendBtn.textContent = `打回给 ${seatSel.value}`; });
    fill(basketEl, 
      h('div.basket-head', h('span.sec-title', '批注篮'), h('span.sec-n.mono', items.length), h('span.grow'),
        h('button.link.small', { onclick: () => { S.basket = []; paintBasket(); pushAnnotations(); } }, '清空'),
        h('span.b-to', seatSel), h('label.check.small', runChk, '立即运行'), sendBtn),
      h('div.basket-list', items.map((b, i) => {
        const noteEl = ui.editing === b.id
          ? h('input.b-edit', { value: b.note, onkeydown: (e) => { if (e.key === 'Enter') { b.note = e.target.value.trim(); ui.editing = null; paintBasket(); pushAnnotations(); } if (e.key === 'Escape') { ui.editing = null; paintBasket(); } }, onblur: (e) => { b.note = e.target.value.trim(); ui.editing = null; paintBasket(); pushAnnotations(); } })
          : h('span.b-note', { title: '点击修改', onclick: () => { ui.editing = b.id; paintBasket(); } }, b.note || h('i.muted', '（无文字，点此补充）'));
        return h('div.b-item',
          h('span.b-num', i + 1),
          h('button.b-loc.mono', { title: `${b.path}\n第 ${b.step ?? '?'} 步 · ${b.lens || ''}`, onclick: () => openRef({ path: b.path, step: b.step, lens: b.lens, locator: b.locator, anchor: b.anchor }) }, `${b.name} @ ${b.locator || '?'}`),
          b.excerpt ? h('span.b-ex', `「${b.excerpt.slice(0, 40)}」`) : null,
          noteEl,
          h('button.icon-btn.b-del', { title: '删除这条批注', onclick: () => { S.basket = S.basket.filter((x) => x !== b); paintBasket(); pushAnnotations(); } }, '×'));
      })));
    const ed = basketEl.querySelector('.b-edit'); if (ed) { ed.focus(); ed.select(); }
  }
  async function sendBasket(seat, run) {
    if (!seat) { toast('先选一个席位'); return; }
    const items = S.basket.slice();
    const text = items.map((b, i) => `${i + 1}. ${b.name} @ ${b.locator || '?'}${b.step != null ? `（第 ${b.step} 步）` : ''}：${b.note || '（见定位）'}`).join('\n');
    const refs = items.map((b) => {
      const r = { path: b.path, step: b.step, lens: b.lens, locator: b.locator, anchor: b.anchor, excerpt: b.excerpt };
      if (b.note) r.note = b.note;
      return r;
    });
    try {
      await api.post({ kind: 'note', text, to: [seat], refs });
      S.basket = []; paintBasket();
      if (run) await api.run(seat, {});
      toast(`已把 ${items.length} 条批注打回给 ${seat}${run ? '，回合已唤起' : ''}`, 'ok', 3000);
      setTimeout(pushAnnotations, 400);
    } catch (e) { toast(`打回失败：${e.message}`); }
  }

  /* ---------- toolbar */
  function paintBar() {
    const t = S.target;
    const lens = currentLens();
    fill(targetBtn, h('span.tb-k', '目标'), h('span.tb-v', t ? t.name : '未选'), h('span.caret', '▾'));
    targetBtn.title = t ? (t.path || t.src) : '换目标';
    const cands = candidates(lensList(), t);
    fill(lensBtn, h('span.tb-k', '插件'), h('span.tb-v', lens ? `${lens.icon ? lens.icon + ' ' : ''}${lens.name || lens.id}` : '—'),
      cands.length > 1 ? h('span.tb-cnt.mono', cands.length) : null, h('span.caret', '▾'));
    annotateBtn.classList.toggle('on', S.annotate);
    followBtn.classList.toggle('on', S.follow);
    const head = headStep();
    if (S.viewStep == null) fill(stepBadge, h('span.live-dot'), h('span', '实时'), head ? h('span.mono.muted', ` · 第 ${head.n} 步`) : null);
    else fill(stepBadge, h('span.review-dot'), h('span', '回看'), h('span.mono', ` 第 ${S.viewStep} 步`), h('span.mono.muted', head ? ` / ${head.n}` : ''));
    stepBadge.classList.toggle('review', S.viewStep != null);
  }
  function paintInfo() {
    const c = S.info && S.info.changes;
    if (!c || !S.lastLoad?.prev) { fill(infoEl, ); return; }
    fill(infoEl, h('span.muted', `对比第 ${S.lastLoad.prev.step} 步 `),
      c.added ? h('span.c-add', `+${c.added}`) : null, c.changed ? h('span.c-chg', `~${c.changed}`) : null, c.removed ? h('span.c-del', `−${c.removed}`) : null,
      !c.added && !c.changed && !c.removed ? h('span.muted', '无变化') : null);
  }
  function paintStagePath() { stagePath.textContent = S.target ? S.target.path || S.target.src : ''; }

  targetBtn.addEventListener('click', () => {
    const inp = h('input.mono', { placeholder: '打开任意路径或 URL，回车' });
    inp.addEventListener('keydown', (e) => { if (e.key === 'Enter' && inp.value.trim()) { closePopovers(); open(inp.value.trim()); } });
    const rows = store.targets.map((raw) => {
      const t = normTarget(raw);
      const lens = candidates(lensList(), t)[0];
      return h('button.menu-item.target-item', { class: S.target && S.target.key === t.key ? 'cur' : '', onclick: () => { closePopovers(); open(raw); } },
        h('span.ti-name', t.name), h('span.ti-dir.mono', t.kind === 'url' ? t.src : dirname(t.path)),
        h('span.ti-meta.mono', [(raw.last_step ?? raw.step) != null ? `#${raw.last_step ?? raw.step}` : null, raw.change, lens ? lens.id : null].filter(Boolean).join(' · ')));
    });
    popover(targetBtn, h('div.menu.target-menu', h('div.menu-cap', `舞台目标 · ${store.targets.length}`), h('div.menu-scroll', rows.length ? rows : h('div.empty.small', '还没有目标')), h('div.menu-input', inp)));
    setTimeout(() => inp.focus());
  });
  lensBtn.addEventListener('click', () => {
    const t = S.target;
    const cands = candidates(lensList(), t);
    const others = lensList().filter((l) => !cands.includes(l));
    const cur = currentLens();
    const auto = !S.lensPick.get(t?.key) && !S.forceLens;
    const item = (l, note) => h('button.menu-item.lens-item', { class: cur && cur.id === l.id ? 'cur' : '', onclick: () => { closePopovers(); if (t) S.lensPick.set(t.key, l.id); S.forceLens = null; load(); } },
      h('span.li-icon', l.icon || '▢'), h('span.li-name', l.name || l.id), h('span.li-id.mono', `${l.id} · p${l.priority ?? 0}${l.origin === 'hub' ? ' · hub' : ''}`), note ? h('span.li-note', note) : null);
    popover(lensBtn, h('div.menu.lens-menu',
      h('button.menu-item', { class: auto ? 'cur' : '', onclick: () => { closePopovers(); if (t) S.lensPick.delete(t.key); S.forceLens = null; load(); } }, '自动（按 priority）'),
      h('div.menu-cap', '匹配的插件'), cands.map((l) => item(l)),
      others.length ? [h('div.menu-cap', '其他插件（强制使用）'), others.map((l) => item(l, '不匹配'))] : null,
      h('div.menu-sep'),
      h('button.menu-item', { onclick: () => { closePopovers(); if (S.frame) S.frame.sig = 'stale'; load(); } }, '重载当前插件')));
  });
  annotateBtn.addEventListener('click', () => setAnnotate(!S.annotate));
  followBtn.addEventListener('click', () => { S.follow = !S.follow; paintBar(); });
  function setAnnotate(on) {
    S.annotate = on; paintBar(); paintBasket();
    send({ type: 'stage:mode', annotate: on });
    view.classList.toggle('annotating', on);
  }

  /* ---------- timeline */
  function paintTimeline() {
    const steps = store.steps;
    const head = headStep();
    const cur = S.viewStep ?? head?.n;
    const tch = new Set(touching(S.target).map((s) => s.n));
    const cells = steps.map((s) => {
      const files = s.files || [];
      const counts = files.reduce((a, f) => { a[f.change] = (a[f.change] || 0) + 1; return a; }, {});
      return h('button.tl-step', {
        class: `${s.n === cur ? 'cur' : ''} ${tch.has(s.n) ? 'touch' : ''} cause-${s.cause || 'x'}`,
        style: seatStyle(s.seat), dataset: { n: s.n },
        title: `第 ${s.n} 步 · ${s.cause || ''} · ${s.seat || ''} · ${fmtTime(s.ts)}\n${s.label || ''}\n` + files.slice(0, 12).map((f) => `${f.change} ${basename(f.path)}`).join('\n') + (files.length > 12 ? `\n…共 ${files.length} 个` : ''),
        onclick: () => review(s.n),
      },
        h('div.tl-top', h('span.tl-n.mono', s.n), h('span.tl-seat', s.seat || ''), s.cause === 'restore' ? h('span.tl-cause', '回退') : s.cause === 'manual' ? h('span.tl-cause', '手动') : null),
        h('div.tl-lbl', shortLabel(s.label) || (files[0] ? basename(files[0].path) : '—')),
        h('div.tl-files.mono', counts.A ? h('span.c-add', `+${counts.A}`) : null, counts.M ? h('span.c-chg', `~${counts.M}`) : null, counts.D ? h('span.c-del', `−${counts.D}`) : null, !files.length ? h('span.muted', '无改动') : null));
    });
    const restoreBtn = S.viewStep != null ? armed(h('button.mini.danger', { title: '把文件回退到这一步（回退本身记成新 step）' }, '回退到此步'), `确认回退到第 ${S.viewStep} 步？`, async () => {
      const n = S.viewStep;
      const r = await guard(api.restore(n), `已回退到第 ${n} 步`);
      if (r !== undefined) { S.viewStep = null; load(); paintTimeline(); }
    }) : null;
    swap(tlEl, [
      h('div.tl-head', h('span.sec-title', '时间轴'), h('span.sec-tag', 'STEPS'), h('span.sec-n.mono', steps.length),
        h('span.grow'),
        S.viewStep != null ? h('button.mini.primary', { onclick: () => { S.viewStep = null; load(); paintTimeline(); } }, '回到实时') : null,
        restoreBtn,
        h('button.mini.ghost', { title: '手动拍一个快照 step', onclick: () => guard(api.snapshot(), '已请求手动快照') }, '快照')),
      h('div.tl-track', cells.length ? cells : h('div.empty.small', '还没有 step。')),
    ]);
    const track = tlEl.querySelector('.tl-track');
    const curEl = track.querySelector('.tl-step.cur');
    if (curEl) track.scrollLeft = Math.max(0, curEl.offsetLeft - track.clientWidth + curEl.offsetWidth + 40);
  }

  function review(n) {
    const head = headStep();
    if (head && n === head.n) S.viewStep = null; else S.viewStep = n;
    // If the current target did not exist yet at step n, switch to something that step touched.
    const st = store.steps.find((s) => s.n === n);
    if (S.target && S.target.kind === 'file' && st) {
      const existed = touching(S.target).some((s) => s.n <= n);
      if (!existed && st.files && st.files.length) setTarget(normTarget(st.files.find((f) => f.change !== 'D') || st.files[0]));
    } else if (!S.target && st && st.files && st.files.length) setTarget(normTarget(st.files[0]));
    load(); paintTimeline();
  }

  /* ---------- open / follow */
  function setTarget(t) {
    S.target = t; S.selection = null; paintSel();
    paintTimeline();
  }
  function open(raw, { step = undefined, lens = null } = {}) {
    let t = normTarget(raw);
    if (!t) return;
    const known = store.targets.map(normTarget).find((x) => x.key === t.key);
    if (known && typeof raw === 'string') t = known;
    if (lens && lensById(lens)) S.lensPick.set(t.key, lens);
    if (step !== undefined) S.viewStep = step;
    setTarget(t);
    load();
  }
  function openRef(ref) {
    const raw = ref.path ? (isUrl(ref.path) ? { kind: 'url', url: ref.path } : ref.path) : ref.url;
    if (!raw) return;
    const t = normTarget(raw);
    let step = null;
    if (ref.step != null && t.kind === 'file') {
      const last = touching(t).slice(-1)[0];
      step = last && ref.step < last.n ? ref.step : null;
    }
    S.pendingFocus = ref.locator || ref.anchor ? { locator: ref.locator, anchor: ref.anchor ?? null } : null;
    const same = S.target && S.target.key === t.key && S.viewStep === step && (!ref.lens || S.frame?.lensId === ref.lens);
    if (same && S.pendingFocus) { send({ type: 'stage:focus', ...S.pendingFocus }); S.pendingFocus = null; return; }
    open(raw, { step, lens: ref.lens });
  }
  store.on('open-ref', openRef);

  function onNewStep(step) {
    paintTimeline();
    if (!step) return;
    if (S.viewStep != null) { paintBar(); return; } // reviewing history: don't yank the view
    const files = (step.files || []).filter((f) => f.change !== 'D');
    const touchesCur = S.target && S.target.kind === 'file' && files.some((f) => samePath(f.path, S.target.path));
    if (S.follow && !touchesCur) {
      let best = null, bestP = -Infinity;
      for (const f of files) {
        const l = candidates(lensList(), normTarget(f))[0];
        const p = l ? Number(l.priority) || 0 : -Infinity;
        if (p > bestP) { best = f; bestP = p; }
      }
      if (best && (bestP > 0 || !S.target)) { setTarget(normTarget(best)); load(); return; }
    }
    if (touchesCur || !S.target) load(); else paintBar();
  }

  /* ---------- store wiring */
  store.on('steps', onNewStep);
  store.on('targets', () => { if (S.target) { const k = store.targets.map(normTarget).find((x) => x.key === S.target.key); if (k && k.size !== S.target.size) S.target.size = k.size; } });
  store.on('lenses', () => {
    if (!S.target) return;
    const want = currentLens();
    if (!want) { load(); return; }
    if (!S.frame || S.frame.lensId !== want.id || S.frame.sig !== sig(want)) { toast(`插件注册表已更新，改用 ${want.name || want.id}`, 'ok', 2400); load(); }
    else paintBar();
  });
  store.on('board', () => { if (S.frame && S.frame.ready) pushAnnotations(); });
  store.on('seats', () => { if (S.basket.length) paintBasket(); });
  store.on('theme', () => { if (S.frame && S.frame.ready && S.target) load(); });

  /* ---------- initial target */
  (function initial() {
    const openP = P.get('open');
    const stepP = P.get('step');
    if (stepP != null && stepP !== '' && !Number.isNaN(Number(stepP))) {
      const n = Number(stepP);
      const head = headStep();
      S.viewStep = head && n >= head.n ? null : n;
    }
    let t = null;
    if (openP) t = store.targets.map(normTarget).find((x) => x.key === normTarget(openP).key) || normTarget(openP);
    else {
      const upto = S.viewStep ?? headStep()?.n;
      const recent = [...store.steps].reverse().filter((s) => upto == null || s.n <= upto);
      outer: for (const s of recent) for (const f of s.files || []) {
        if (f.change === 'D') continue;
        const l = candidates(lensList(), normTarget(f))[0];
        if (l && (Number(l.priority) || 0) > 0) { t = normTarget(f); break outer; }
      }
      if (!t) { const first = recent.flatMap((s) => s.files || []).find((f) => f.change !== 'D'); if (first) t = normTarget(first); }
      if (!t && store.targets[0]) t = normTarget(store.targets[0]);
    }
    S.target = t;
    // Deep link `focus=<locator>`: scroll the artefact to that spot once rendered. When a note already sits on the
    // same locator its structured anchor is reused; otherwise the lens gets the locator string alone.
    const focusP = P.get('focus');
    if (focusP && t) {
      let anchor = null;
      for (const n of store.notes) for (const r of n.refs || []) {
        const rp = r.path || r.url;
        if (r.locator === focusP && (t.kind === 'file' ? samePath(rp, t.path) : rp === t.src)) anchor = r.anchor ?? null;
      }
      S.pendingFocus = { locator: focusP, anchor };
    }
    view.classList.toggle('annotating', S.annotate);
    paintTimeline(); paintBasket(); load();
  })();

  // Self-test hooks for app/selftest (no behaviour of their own).
  window.__HB_STAGE = { get S() { return S; }, open, review, setAnnotate, openRef, sendBasket, frame: () => S.frame?.el || null };
}
