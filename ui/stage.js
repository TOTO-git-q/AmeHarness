// 舞台: artifact rail + Lens container (host side of ARCHITECTURE.md §5) + step timeline.
// Lenses are discovered only through /api/lenses and picked by the generic match rules (ext/glob/url/mime +
// priority). No lens id is ever special-cased here. Every lens runs with chrome:"compact" (the host shows name, step
// and change counts; the lens keeps only its own controls). Compare = a swipe: the previous and the current version in
// two same-lens frames stacked at the same size, a draggable divider uncovering one over the other.
import { h, fill, seatColor, samePath, pathKey, basename, isUrl, shortName, icon, clamp, rafThrottle, normPath, fmtTime, fmtBytes, pxImg, debounce } from './util.js';
import { tip, hideTip } from './tip.js';
import { kv, avatar, turnCost, fmtCost } from './seatviz.js';
import { toast } from './toast.js';
import { anchoredPopup, toggleWindow } from './windows.js';
import { inline } from './md.js';

const MIME = {
  html: 'text/html', htm: 'text/html', css: 'text/css', js: 'text/javascript', mjs: 'text/javascript', json: 'application/json',
  md: 'text/markdown', txt: 'text/plain', csv: 'text/csv', tsv: 'text/tab-separated-values', xml: 'application/xml', svg: 'image/svg+xml',
  png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', gif: 'image/gif', webp: 'image/webp', bmp: 'image/bmp', pdf: 'application/pdf',
  docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  xlsx: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  pptx: 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
  glb: 'model/gltf-binary', gltf: 'model/gltf+json', obj: 'model/obj', stl: 'model/stl', mp4: 'video/mp4', webm: 'video/webm', mp3: 'audio/mpeg', wav: 'audio/wav',
  py: 'text/x-python', ts: 'text/typescript', yaml: 'text/yaml', yml: 'text/yaml', toml: 'text/toml', sh: 'text/x-shellscript',
};
const TOKEN_NAMES = ['--hb-bg', '--hb-surface', '--hb-surface-2', '--hb-border', '--hb-text', '--hb-muted', '--hb-accent',
  '--hb-added', '--hb-added-bg', '--hb-changed', '--hb-changed-bg', '--hb-removed', '--hb-removed-bg', '--hb-pin', '--hb-font', '--hb-mono', '--hb-radius',
  '--hb-chrome-font', '--hb-chrome-font-src', '--hb-bevel-hi', '--hb-bevel-lo'];

/* ---------------------------------------------------------------- targets + generic lens matching (§5) */
export function normTarget(t) {
  if (!t) return null;
  if (typeof t === 'string') t = isUrl(t) ? { kind: 'url', url: t } : { kind: 'file', path: t };
  const kind = t.kind === 'url' || (!t.path && t.url && isUrl(t.url)) ? 'url' : 'file';
  const path = kind === 'file' ? normPath(t.path) : null;
  const src = kind === 'url' ? t.url : null;
  const name = t.name || basename(kind === 'file' ? path : String(src).split(/[?#]/)[0]) || src;
  const dot = name.lastIndexOf('.');
  const ext = (t.ext || (dot > 0 ? name.slice(dot) : '')).toLowerCase();
  return { kind, path, src, name, ext, size: t.size ?? null, mtime: t.mtime ?? null, kernelUrl: kind === 'file' ? t.url || null : null, key: kind === 'file' ? 'f:' + pathKey(path) : 'u:' + src };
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
const mimeOf = (t) => MIME[t.ext.replace(/^\./, '')] || '';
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
/** How much a target is worth putting in front of the person, as [glance, lens priority]. glance: the lens shows it
 *  as something to look at (a picture, a page, a document) rather than to read. A lens says so in lens.json `glance`:
 *  true for everything it opens, or a match-shaped subset of it. Nothing opens it: null. */
export function followRank(lenses, t) {
  const lens = candidates(lenses, t)[0];
  if (!lens) return null;
  const g = lens.glance;
  return [g === true || (!!g && !!lensScore({ match: g }, t)) ? 1 : 0, Number(lens.priority) || 0];
}
const rankDiff = (a, b) => a[0] - b[0] || a[1] - b[1];
/** lens.json.icon: an image path (relative to the lens base, shown at an integer pixel scale) or a glyph. */
export function lensIcon(lens, slot = 32) {
  const ic = lens && lens.icon;
  if (ic && /\.(png|gif|webp|svg|jpe?g)$/i.test(ic)) return pxImg((lens.base || '') + ic, slot, 'lens-ico');
  // a glyph is drawn in the pixel face, so only at one of its crisp sizes
  const fs = [12, 14, 16, 20, 22, 24, 32, 40, 48].reduce((a, b) => (Math.abs(b - slot * 0.7) < Math.abs(a - slot * 0.7) ? b : a));
  return h('span.lens-ico.glyph', { style: { width: slot + 'px', height: slot + 'px', 'font-size': fs + 'px' } }, ic || '▢');
}

/** A file name that may wrap only at its own separators (. _ - /), never mid-word. */
function breakable(name) {
  const parts = String(name).split(/(?<=[._\-/])/);
  return parts.flatMap((p, i) => (i ? [h('wbr'), p] : [p]));
}
/** A version record with no stored bytes (only its size was noted) cannot be shown at that step. */
const snapless = (rec) => !!rec && rec.change !== 'D' && (rec.stored === false || !rec.sha);

/* ---------------------------------------------------------------- embedded browser */
const GEMINI_URL = 'https://gemini.google.com/app';
const AISTUDIO_URL = 'https://aistudio.google.com/prompts/new_chat';
const BROWSER_KEYS = new Map(Object.entries({
  Backspace: 8, Enter: 13, Tab: 9, Escape: 27, ArrowUp: 38, ArrowDown: 40, ArrowLeft: 37, ArrowRight: 39,
}));

function initBrowserPane(store) {
  let api = null, timer = null, status = null, instance = null, tabs = [];
  let targetId = null, wantedSeat = null, preferredUrl = GEMINI_URL, loginStatus = null, streamTarget = null;
  let refreshRequest = null, loginRequest = null, action = null;
  let tabsSig = '', urlTarget = null, shownUrl = '';
  let composing = false, committedText = null, pointer = null, lastMove = -Infinity;
  let inputTail = Promise.resolve(), inputGeneration = 0;
  const current = () => api !== null && api === store.api;
  const selectedTab = () => tabs.find((tab) => tab.target_id === targetId);
  const watching = (tab) => !!tab?.binding_id && !tab.takeover_active;
  const button = (label, onclick, primary = false) =>
    h(primary ? 'button.ngo-btn.primary' : 'button.ngo-btn', { type: 'button', onclick }, label);
  const startBrowser = (headless, url = preferredUrl) => run((client) => client.browserStart({ headless, url }));
  const inlineAiStudio = button('启动并前往 AI Studio', () => startBrowser(true, AISTUDIO_URL), true);
  const inlineGemini = button('启动并前往 Gemini', () => startBrowser(true, GEMINI_URL));
  const windowStart = button('弹窗启动登录', () => startBrowser(false, preferredUrl));
  const guide = h('div.br-guide.ngo-box', { hidden: true },
    h('div.br-guide-h', '内嵌浏览器'),
    h('div.br-guide-steps',
      h('div', '1. 启动独立托管浏览器（本机 Chrome / Edge，不干扰日常浏览器）'),
      h('div', '2. 登录 Google AI Studio / Gemini 账号（登录一次即可长期记住）'),
      h('div', '3. 登录后可在此随时切换标签页，实时观看 AI 操作')),
    h('div.br-guide-acts', inlineAiStudio, inlineGemini, windowStart));
  const addAiStudio = button('+ AI Studio', () => run((client) => client.browserOpenTab(AISTUDIO_URL), { selectNew: true }));
  const addGemini = button('+ Gemini', () => run((client) => client.browserOpenTab(GEMINI_URL), { selectNew: true }));
  const tabBar = h('div.br-tabs', { hidden: true });
  const recall = button('收回内嵌观看', () => changeVisibility(false));
  const popout = button('弹出完整窗口登录', () => changeVisibility(true));
  const recheck = button('重新检测登录', () => detectLogin());
  const visibleBanner = h('div.br-banner', { hidden: true },
    '当前已弹出独立浏览器窗口方便登录或验证，完成后点击右侧切回内嵌实时观看', recall);
  const loginBanner = h('div.br-banner', { hidden: true },
    '检测到需要登录 Google 账号：可直接点击下方画面操作，或弹窗完成两步验证 / Passkey', popout, recheck);
  const back = button('←', () => navigate({ action: 'back' }));
  const forward = button('→', () => navigate({ action: 'forward' }));
  const reload = button('↻', () => navigate({ action: 'reload' }));
  const urlInput = h('input.ngo-input.br-url', { type: 'text', 'aria-label': 'URL' });
  const takeover = button('接管操作', () => {
    const tab = selectedTab();
    if (tab?.binding_id) run((client) => tab.takeover_active
      ? client.browserTakeoverEnd(tab.binding_id) : client.browserTakeoverBegin(tab.binding_id));
  });
  const visibility = button('弹窗登录', () => changeVisibility(!status?.visible));
  const loginBadge = h('span.br-ok-badge', { hidden: true }, '✓ 已登录');
  const close = button('关闭', () => {
    if (instance) run((client) => client.browserStop(instance.id), { pauseStream: true });
  });
  const bar = h('div.br-bar', { hidden: true }, back, forward, reload, urlInput, takeover, visibility, loginBadge, close);
  const img = h('img.br-stream', { alt: '', draggable: false });
  const ime = h('input.br-ime', { type: 'text', tabIndex: -1, autocomplete: 'off' });
  const watchTag = h('span.br-watch-tag', { hidden: true }, '实时观看中');
  const viewport = h('div.br-viewport', { hidden: true }, img, ime, watchTag);
  const el = h('div.br-pane', { hidden: true }, guide, tabBar, visibleBanner, loginBanner, bar, viewport);

  function clearStream() {
    if (streamTarget === null) return;
    streamTarget = null;
    inputGeneration++;
    img.src = '';
    if (pointer && img.hasPointerCapture(pointer.id)) img.releasePointerCapture(pointer.id);
    pointer = null;
    lastMove = -Infinity;
    composing = false;
    committedText = null;
    ime.value = '';
    ime.blur();
  }
  img.addEventListener('error', clearStream);

  function paint() {
    const tab = selectedTab();
    const running = !!instance;
    const visible = status?.visible === true;
    const busy = action !== null;
    guide.hidden = running;
    inlineAiStudio.disabled = inlineGemini.disabled = windowStart.disabled = busy;
    tabBar.hidden = bar.hidden = !running;
    visibleBanner.hidden = !running || !visible;
    loginBanner.hidden = !running || visible || loginStatus?.state !== 'needs_login';
    loginBadge.hidden = loginStatus?.state !== 'ready';
    viewport.hidden = !running || !tab || visible || !!action?.pauseStream;
    watchTag.hidden = !watching(tab);
    const labels = tabs.map((t) => t.seat_id
      ? `${store.label(t.seat_id)} · ${t.takeover_active ? '接管中' : '自动'}` : t.title || t.url || '新标签页');
    const sig = JSON.stringify([tabs.map((t) => t.target_id), labels]);
    if (sig !== tabsSig) {
      tabsSig = sig;
      fill(tabBar, tabs.map((t, i) => {
        const select = () => { wantedSeat = null; selectTab(t.target_id); paint(); detectLogin(); };
        return h('div.br-tab', { onclick: select },
          h('span.br-tab-t', { role: 'button', tabIndex: 0, onkeydown: (ev) => {
            if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); select(); }
          } }, labels[i]),
          h('button.br-tab-x', { type: 'button', onclick: (ev) => {
            ev.stopPropagation();
            if (tabs.length > 1) run((client) => client.browserCloseTab(t.target_id));
          } }, '×'));
      }), addAiStudio, addGemini);
    }
    tabs.forEach((t, i) => {
      const node = tabBar.children[i];
      const active = t.target_id === targetId;
      node.classList.toggle('active', active);
      node.firstElementChild.setAttribute('aria-pressed', String(active));
      node.lastElementChild.disabled = busy || tabs.length < 2;
    });
    addAiStudio.disabled = addGemini.disabled = recall.disabled = popout.disabled = recheck.disabled = visibility.disabled = close.disabled = busy;
    back.disabled = forward.disabled = reload.disabled = urlInput.disabled = busy || !tab;
    takeover.hidden = !tab?.binding_id;
    takeover.disabled = busy;
    takeover.textContent = tab?.takeover_active ? '交回托管' : '接管操作';
    visibility.textContent = visible ? '收回内嵌' : '弹窗登录';
    const url = tab?.url || '';
    if (urlTarget !== targetId || (shownUrl !== url && document.activeElement !== urlInput)) {
      urlTarget = targetId;
      shownUrl = url;
      urlInput.value = url;
    }
    const stream = current() && !viewport.hidden ? targetId : null;
    if (stream !== streamTarget) {
      clearStream();
      if (stream) { streamTarget = stream; img.src = api.browserStreamUrl(stream); }
    } else if (watching(tab) && document.activeElement === ime) {
      ime.blur();
    }
  }

  function selectTab(id) {
    if (id === targetId) return;
    clearStream();
    targetId = id;
    loginStatus = loginRequest = null;
  }
  function pickTab(preferred = targetId) {
    const seatTab = wantedSeat && tabs.find((t) => t.seat_id === wantedSeat && (!t.session_id || t.session_id === store.sid));
    if (seatTab) wantedSeat = null;
    selectTab(seatTab?.target_id || tabs.find((t) => t.target_id === preferred)?.target_id || tabs[0]?.target_id || null);
  }
  async function detectLogin() {
    if (!current() || action || !targetId || loginRequest) return;
    const request = loginRequest = {};
    const result = await api.browserLoginStatus(targetId).catch(() => null);
    if (!current() || loginRequest !== request) return;
    loginRequest = null;
    loginStatus = result;
    paint();
  }
  async function refresh(preferred) {
    if (!current() || action || refreshRequest) return;
    const request = refreshRequest = {};
    const [nextStatus, nextTabs] = await Promise.all([
      store.refreshBrowser(), api.browserTabs().catch(() => null),
    ]);
    if (!current() || refreshRequest !== request) return;
    refreshRequest = null;
    status = nextStatus;
    tabs = nextTabs?.tabs ?? status?.tabs ?? [];
    const running = (status?.instances || []).filter((i) => i.status === 'running');
    instance = running.find((i) => i.id === tabs[0]?.instance_id) || running.findLast((i) => i.owned) || running.at(-1) || null;
    pickTab(preferred);
    paint();
    detectLogin();
  }
  async function run(change, { pauseStream = false, selectNew = false } = {}) {
    if (!current() || action) return;
    const client = api;
    const operation = action = { pauseStream };
    refreshRequest = loginRequest = null;
    inputGeneration++;
    paint();
    let result;
    try { result = await change(client); }
    catch (e) { if (current() && api === client) toast(e.message, 'bad'); }
    if (store.api !== client || action !== operation) return;
    action = null;
    if (current()) {
      if (selectNew && result?.tab) wantedSeat = null;
      refresh(selectNew ? result?.tab?.target_id : undefined);
    } else {
      store.refreshBrowser();
    }
  }
  function changeVisibility(visible) {
    const url = selectedTab()?.url || preferredUrl;
    run((client) => client.browserVisibility(visible, visible ? url : undefined), { pauseStream: true });
  }
  function navigate(opts) {
    if (targetId) run((client) => client.browserNavigate(targetId, opts));
  }
  urlInput.addEventListener('keydown', (ev) => {
    if (ev.key !== 'Enter' || ev.isComposing) return;
    ev.preventDefault();
    const url = urlInput.value.trim();
    if (url) navigate({ url });
    urlInput.blur();
  });

  const canInput = () => current() && !!streamTarget && !action && !watching(selectedTab());
  function sendInput(kind, params) {
    if (!canInput()) return;
    const client = api, id = streamTarget, generation = inputGeneration;
    inputTail = inputTail.then(() => {
      if (canInput() && api === client && streamTarget === id && inputGeneration === generation) {
        return client.browserViewInput(id, kind, params);
      }
    }).catch(() => {});
  }
  function imagePoint(ev, dragging = false) {
    const rect = img.getBoundingClientRect();
    const width = img.naturalWidth || 1280, height = img.naturalHeight || 840;
    const scale = Math.min(rect.width / width, rect.height / height);
    if (!scale) return null;
    const x = (ev.clientX - rect.left - (rect.width - width * scale) / 2) / scale;
    const y = (ev.clientY - rect.top - (rect.height - height * scale) / 2) / scale;
    if (!dragging && (x < 0 || y < 0 || x >= width || y >= height)) return null;
    return { x: clamp(x, 0, width - 1), y: clamp(y, 0, height - 1) };
  }
  img.addEventListener('pointerdown', (ev) => {
    if (ev.button !== 0 || pointer || !current()) return;
    ev.preventDefault();
    if (watching(selectedTab())) {
      toast('正在实时观看，点上方「接管操作」即可直接操作', 'warn', 2400);
      return;
    }
    const point = imagePoint(ev);
    if (!point || !canInput()) return;
    ime.focus({ preventScroll: true });
    img.setPointerCapture(ev.pointerId);
    pointer = { id: ev.pointerId, point };
    sendInput('mouse', { type: 'mousePressed', button: 'left', buttons: 1, clickCount: 1, ...point });
  });
  img.addEventListener('pointermove', (ev) => {
    if (ev.pointerId !== pointer?.id || !(ev.buttons & 1) || ev.timeStamp - lastMove < 50) return;
    const point = imagePoint(ev, true);
    if (!point) return;
    lastMove = ev.timeStamp;
    pointer.point = point;
    sendInput('mouse', { type: 'mouseMoved', button: 'left', buttons: 1, ...point });
  });
  const release = (ev) => {
    if (ev.pointerId !== pointer?.id) return;
    const point = ev.type === 'pointerup' ? imagePoint(ev, true) || pointer.point : pointer.point;
    pointer = null;
    sendInput('mouse', { type: 'mouseReleased', button: 'left', buttons: 0, clickCount: 1, ...point });
  };
  for (const event of ['pointerup', 'pointercancel', 'lostpointercapture']) img.addEventListener(event, release);
  img.addEventListener('wheel', (ev) => {
    const point = imagePoint(ev);
    if (!point || !canInput()) return;
    ev.preventDefault();
    sendInput('mouse', { type: 'mouseWheel', ...point, deltaX: ev.deltaX, deltaY: ev.deltaY });
  }, { passive: false });

  function commitText(text) {
    if (text) sendInput('text', { text });
    ime.value = '';
  }
  ime.addEventListener('compositionstart', () => { composing = true; committedText = null; });
  ime.addEventListener('compositionend', (ev) => {
    if (!composing) return;
    composing = false;
    committedText = ev.data || null;
    commitText(committedText);
  });
  ime.addEventListener('input', (ev) => {
    if (composing || ev.isComposing) return;
    const repeatedCommit = committedText !== null && ev.data === committedText && /Composition/.test(ev.inputType);
    committedText = null;
    commitText(repeatedCommit ? '' : ime.value);
  });
  ime.addEventListener('keydown', (ev) => {
    if (composing || ev.isComposing || ev.keyCode === 229 || !BROWSER_KEYS.has(ev.key)) return;
    ev.preventDefault();
    ev.stopPropagation();
    const key = ev.key, windowsVirtualKeyCode = BROWSER_KEYS.get(key);
    for (const type of ['rawKeyDown', 'keyUp']) sendInput('keyboard', { type, key, windowsVirtualKeyCode });
  });

  function start() {
    if (current()) return;
    stop();
    api = store.api;
    timer = setInterval(() => { if (current()) refresh(); else stop(); }, 2500);
    refresh();
  }
  function stop() {
    clearInterval(timer);
    timer = api = refreshRequest = loginRequest = null;
    clearStream();
  }
  function focusSeat(seatId) {
    if (!seatId) { preferredUrl = GEMINI_URL; return; }
    wantedSeat = seatId;
    preferredUrl = store.seat(seatId)?.harness === 'aistudio-web' ? AISTUDIO_URL : GEMINI_URL;
    if (current()) { pickTab(); paint(); detectLogin(); }
  }
  function reset() {
    stop();
    action = status = instance = wantedSeat = null;
    tabs = [];
    selectTab(null);
    paint();
  }
  return { el, start, stop, focusSeat, reset };
}

/* ================================================================ stage */
export function initStage(root, store, ui) {
  const P = store.params;
  const S = {
    mode: 'files', target: null, viewStep: null, lensPick: new Map(), annotate: P.get('annotate') === '1', follow: P.get('follow') !== '0',
    compare: false, split: 0.5, frames: [], states: new Map(), readyReported: false, pendingFocus: null, temp: null, hintSeat: null,
    lastPt: null, sel: null, hoverSaved: null, info: null, noSnap: false,
  };
  if (P.get('lens')) S.forceLens = P.get('lens');

  /* ---------- DOM */
  const nameEl = h('div.sb-name');
  const lensBtn = h('button.ngo-btn.tool-btn.sb-lens');
  const annBtn = h('button.ngo-btn.tool-btn.sb-ann', icon('edit', 16), h('span', '批注'));
  const wideBtn = h('button.ngo-btn.tool-btn.sb-wide');
  tip(lensBtn, () => { const l = currentLens(); return l ? kv([['视图', l.name || l.id], ['id', l.id], ['优先级', l.priority ?? 0], ['来源', l.origin || '—']], '视图') : null; });
  tip(annBtn, () => h('div.tip-text', '批注模式：在作品上点选位置，写一句话带回对话'));
  tip(wideBtn, () => h('div.tip-text', ui.layout?.wide ? '还原三栏宽度' : '让舞台占 60% 宽，适合精修网页 / 文档 / 表格'));
  wideBtn.onclick = () => ui.layout?.setWide(!ui.layout.wide);
  const stageBar = h('div.stage-bar', { hidden: true }, nameEl, h('span.grow'), lensBtn, annBtn, wideBtn);
  const railList = h('div.art-list');
  const rail = h('div.art-rail', railList);
  const frameHost = h('div.frame-host');
  const skel = h('div.stage-skel', h('i'), h('i'), h('i'));
  const pinKey = h('button.pin-key', { hidden: true }, icon('bookmark', 16), h('span', '引用'));
  const notePop = h('div.note-pop.ngo-box', { hidden: true });
  const noSnap = h('div.no-snap', { hidden: true }, h('div.ns-page', pxImg('/ui/img/file.png', 64), h('span.ns-x')));
  tip(noSnap, () => h('div.tip-text', '这一步没有留底'));
  const view = h('div.stage-view', frameHost, skel, noSnap, pinKey, notePop);
  const tlTrack = h('div.tl-track');
  const liveBtn = h('button.ngo-btn.tool-btn.tl-live', h('span', '▶ 回到实时'));
  const cmpBtn = h('button.ngo-btn.tool-btn.tl-cmp', { hidden: true }, h('span', '对比'));
  tip(liveBtn, () => h('div.tip-text', '离开回看，回到文件的最新实时内容'));
  tip(cmpBtn, () => h('div.tip-text', '左右拖动分界线，对比这一版和上一版'));
  const timeline = h('div.timeline', { hidden: true }, tlTrack, cmpBtn, liveBtn);
  const filesTab = h('button.ngo-tab.active', { type: 'button', 'aria-pressed': 'true', onclick: () => setMode('files') }, '文件');
  const browserTab = h('button.ngo-tab', { type: 'button', 'aria-pressed': 'false', onclick: () => setMode('browser') }, '浏览器');
  const modeBar = h('div.stage-mode-bar', filesTab, browserTab);
  const browser = initBrowserPane(store);
  const main = h('div.stage-main', modeBar, stageBar, view, timeline, browser.el);
  root.append(rail, main);
  function paintLayout() {
    const wide = !!ui.layout?.wide;
    fill(wideBtn, h('span', wide ? '⤡ 还原' : '⤢ 宽屏'));
    wideBtn.setAttribute('aria-pressed', String(wide));
  }
  function syncBrowser() {
    if (S.mode === 'browser' && !ui.layout?.collapsed) browser.start();
    else browser.stop();
  }
  ui.layout?.onChange(() => { paintLayout(); applySplit(); syncBrowser(); });

  function setMode(mode) {
    if (mode === S.mode || (mode !== 'files' && mode !== 'browser')) return;
    S.mode = mode;
    const inBrowser = mode === 'browser';
    filesTab.classList.toggle('active', !inBrowser);
    filesTab.setAttribute('aria-pressed', String(!inBrowser));
    browserTab.classList.toggle('active', inBrowser);
    browserTab.setAttribute('aria-pressed', String(inBrowser));
    rail.hidden = view.hidden = inBrowser;
    browser.el.hidden = !inBrowser;
    syncBrowser();
    paintBar();
    paintTimeline();
    if (!inBrowser) applySplit();
    ui.stageModeChanged?.();
  }
  function openBrowser({ seatId } = {}) {
    browser.focusSeat(seatId);
    setMode('browser');
  }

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
    const cs = getComputedStyle(document.body);
    const out = {};
    for (const k of TOKEN_NAMES) { const v = cs.getPropertyValue(k).trim(); if (v) out[k] = v; }
    return out;
  }
  const stateKey = (lid) => `${S.target?.key}|${lid}`;

  /* ---------- artifact rail: files by the work that made them (任务), or by folder (目录); a search box over both */
  // Every file the board knows a turn changed or wrote (kernel: topology.artifacts ∪ targets, scratch already left
  // out by the kit's `rail` policy), plus the file on stage if it came from a search.
  function fileItems() {
    const T = store.topology.artifacts || [];
    const byPath = new Map(T.map((a) => [pathKey(a.path), a]));
    const out = [];
    for (const t of store.targets) {
      if (t.kind === 'file' && t.exists === false) continue;
      const k = t.kind === 'file' ? pathKey(t.path) : null;
      out.push({ t: normTarget(t), a: k ? byPath.get(k) || null : null, raw: t });
      if (k) byPath.delete(k);
    }
    for (const a of byPath.values()) out.push({ t: normTarget({ kind: 'file', path: a.path, name: a.name }), a, raw: a });
    return out;
  }
  const R = { view: localStorage.getItem('hb.rail.view') || 'task', q: '', openTasks: new Map(), openDirs: new Map(), far: null, farQ: '' };
  const qIn = h('input.rail-q', { spellcheck: false, type: 'search' });
  const tabTask = h('button', { dataset: { view: 'task' } }, h('span', '任务'));
  const tabDir = h('button', { dataset: { view: 'dir' } }, h('span', '目录'));
  const railHead = h('div.rail-head', h('label.rail-qbox', icon('fsearch', 16), qIn), h('div.ngo-seg.rail-tabs', { role: 'radiogroup' }, tabTask, tabDir));
  rail.prepend(railHead);
  for (const b of [tabTask, tabDir]) b.onclick = () => { R.view = b.dataset.view; localStorage.setItem('hb.rail.view', R.view); paintRail(); };
  qIn.addEventListener('input', () => { R.q = qIn.value.trim(); paintRail(); farSearch(); });
  qIn.addEventListener('keydown', (ev) => { if (ev.key === 'Escape') { ev.stopPropagation(); qIn.value = ''; R.q = ''; paintRail(); } });

  function fileRow({ t, a, raw }, { dir = true } = {}) {
    const provenance = a?.provenance ?? raw?.provenance;
    const lens = candidates(lensList(), t)[0];
    const turns = store.state?.turns || [];
    const liveSeat = a?.live_turn ? (turns.find((x) => x.id === a.live_turn)?.seat || store.live.get(a.live_turn)?.seat) : null;
    const own = t.path ? t.path.match(/\/turns\/(t-\d+)\/out\/[^/]*$/) : null; // a turn's product: say which turn
    const parent = own ? own[1] : t.path ? t.path.split('/').slice(-2, -1)[0] || '' : '';
    const row = h(`button.art-f${S.target && S.target.key === t.key ? '.cur' : ''}${liveSeat ? '.live' : ''}`,
      { dataset: { key: t.key, path: t.path || t.src || '' }, style: liveSeat ? { '--seat': seatColor(liveSeat) } : {} },
      lensIcon(lens, 16), h('span.af-name', t.name), dir && parent ? h('span.af-dir', parent) : null);
    tip(row, () => kv([['path', t.path || t.src], ['lens', lens ? lens.id : '—'], ['size', fmtBytes(t.size)], a?.last_step != null ? ['last_step', a.last_step] : null,
      provenance === 'unknown' ? ['来源', '待核'] : null,
      ...(a?.seats || []).map((x) => [store.label(x.seat), x.steps ? `${x.steps} steps · last ${x.last_step}` : '—'])]), { delay: 500 });
    row.onclick = () => open(t, { step: null });
    return row;
  }
  /** What a turn pointed its reader at (task.declared: its [show] lines, its receipt's artifacts), in its own order:
   *  a file is one item; a folder is {dir, inside} holding every listed file below it. */
  function pointedAt(k, byKey) {
    return (k.declared || []).map((d) => {
      const key = pathKey(d);
      const hit = byKey.get(key);
      if (hit) return hit;
      const inside = [...byKey].filter(([p]) => p.startsWith(key + '/')).map(([, x]) => x).sort((a, b) => a.t.name.localeCompare(b.t.name));
      return inside.length ? { dir: d, inside } : { t: normTarget(d), a: null, raw: null };
    });
  }
  /** One piece of work: who did it, what it was about, how many files. What it pointed at comes first, then the rest
   *  of what it changed; click opens the card, click again folds it. */
  function taskCard(k, shown, rest, i) {
    const key = k.turn || '';
    const open = R.openTasks.has(key) ? R.openTasks.get(key) : (k.live || i === 0);
    const who = k.seat ? store.label(k.seat) : '';
    const when = (k.ended || k.started || k.last_ts) ? fmtTime(k.ended || k.started || k.last_ts).slice(-8, -3) : '';
    const count = rest.length + shown.reduce((n, x) => n + (x.dir ? x.inside.length : 1), 0);
    const cost = turnCost(store.turnById(key));
    const head = h(`button.task-h${k.live ? '.live' : ''}${open ? '.open' : ''}${S.hintSeat && k.seat === S.hintSeat ? '.hint' : ''}`,
      { dataset: { turn: key, seat: k.seat || '' }, style: { '--seat': k.seat ? seatColor(k.seat) : 'var(--ngo-muted)' } },
      h('span.task-top', h('span.task-who', who || '—'), h('span.task-when', when), cost != null ? h('span.task-when', fmtCost(cost)) : null, h('span.task-n', String(count))),
      h('span.task-title', inline(k.title || k.label || '')));
    tip(head, () => kv([['turn', k.turn || '—'], ['seat', who || '—'], ['status', k.status || '—'], k.from ? ['from', store.label(k.from)] : null, k.trigger != null ? ['trigger', '#' + k.trigger] : null,
      cost != null ? ['花费（按 API 价折算）', fmtCost(cost)] : null]), { delay: 700 });
    head.onclick = () => { R.openTasks.set(key, !open); paintRail(); };
    if (!open) return h('div.task', head);
    const rows = [];
    for (const x of shown) {
      if (!x.dir) { rows.push(fileRow(x, { dir: false })); continue; }
      const dkey = key + ':' + pathKey(x.dir);
      const dopen = R.openDirs.has(dkey) ? R.openDirs.get(dkey) : true; // it was pointed at: start unfolded
      const dh = h(`button.dir-h${dopen ? '.open' : ''}`, { style: { '--depth': 0 } }, h('span.dir-chev'), h('span.dir-name', basename(x.dir)), h('span.task-n', String(x.inside.length)));
      dh.onclick = () => { R.openDirs.set(dkey, !dopen); paintRail(); };
      rows.push(dh);
      if (dopen) for (const it of x.inside) { const r = fileRow(it, { dir: false }); r.style.setProperty('--depth', 1); rows.push(r); }
    }
    return h('div.task', head,
      rows.length ? h('div.task-files.shown', rows) : null,
      rows.length && rest.length ? h('div.rail-sep') : null,
      rest.length ? h('div.task-files', rest.map((it) => fileRow(it, { dir: false }))) : null);
  }
  /** Folders as a tree: the project's own files under its folder name, a turn's products under that turn. */
  function dirTree(items) {
    const cwd = normPath(store.state?.session?.cwd || '');
    const top = new Map();
    for (const it of items) {
      const p = it.t.path;
      if (!p) continue;
      let rootName, rest;
      const m = p.match(/\/turns\/(t-\d+)\/out\/(.*)$/);
      if (cwd && samePath(p.slice(0, cwd.length), cwd) && p[cwd.length] === '/') { rootName = basename(cwd); rest = p.slice(cwd.length + 1); }
      else if (m) { rootName = m[1]; rest = m[2]; }
      else { const parts = p.split('/'); rest = parts.pop(); rootName = parts.slice(-2).join('/'); }
      if (!top.has(rootName)) top.set(rootName, { name: rootName, dirs: new Map(), files: [], turn: m && !(cwd && p.startsWith(cwd + '/')) ? Number(m[1].slice(2)) : null });
      let node = top.get(rootName);
      const segs = rest.split('/');
      for (const s of segs.slice(0, -1)) {
        if (!node.dirs.has(s)) node.dirs.set(s, { name: s, dirs: new Map(), files: [] });
        node = node.dirs.get(s);
      }
      node.files.push(it);
    }
    const count = (n) => n.files.length + [...n.dirs.values()].reduce((a, d) => a + count(d), 0);
    const rows = [];
    const walk = (n, path, depth) => {
      const key = path;
      const open = R.openDirs.has(key) ? R.openDirs.get(key) : depth === 0 && !n.turn; // a turn's own folder starts folded
      const head = h(`button.dir-h${open ? '.open' : ''}`, { style: { '--depth': depth } }, h('span.dir-chev'), h('span.dir-name', n.name), h('span.task-n', String(count(n))));
      head.onclick = () => { R.openDirs.set(key, !open); paintRail(); };
      rows.push(head);
      if (!open) return;
      for (const d of [...n.dirs.values()].sort((a, b) => a.name.localeCompare(b.name))) walk(d, key + '/' + d.name, depth + 1);
      for (const it of n.files.sort((a, b) => a.t.name.localeCompare(b.t.name))) { const r = fileRow(it, { dir: false }); r.style.setProperty('--depth', depth + 1); rows.push(r); }
    };
    // the project's folders first, then each turn's products, newest turn on top
    for (const n of [...top.values()].sort((a, b) => (a.turn == null ? -1 : b.turn == null ? 1 : b.turn - a.turn))) walk(n, n.name, 0);
    return rows;
  }
  function paintRail() {
    const items = fileItems();
    const byKey = new Map(items.filter((x) => x.t.path).map((x) => [pathKey(x.t.path), x]));
    for (const b of [tabTask, tabDir]) b.setAttribute('aria-checked', String(R.view === b.dataset.view));
    const sel = ui.topo?.selected || null;
    let body;
    if (R.q) {
      const q = R.q.toLowerCase();
      const hits = items.filter((x) => (x.t.path || x.t.src || '').toLowerCase().includes(q));
      const seen = new Set(hits.map((x) => x.t.key));
      const far = R.farQ === R.q ? (R.far || []).map((x) => ({ t: normTarget(x), a: null, raw: x })).filter((x) => !seen.has(x.t.key)) : [];
      body = [...hits.map((x) => fileRow(x)), far.length ? h('div.rail-sep') : null, ...far.map((x) => fileRow(x))];
    } else if (R.view === 'dir') {
      body = dirTree(items);
    } else {
      const tasks = (store.topology.tasks || []).filter((k) => !sel || k.seat === sel);
      const used = new Set();
      body = tasks.map((k, i) => {
        const shown = pointedAt(k, byKey);
        const taken = new Set(shown.flatMap((x) => (x.dir ? x.inside : [x])).map((x) => x.t.key));
        const rest = k.files.map((p) => byKey.get(pathKey(p))).filter((x) => x && !taken.has(x.t.key));
        for (const key of taken) used.add(key);
        rest.forEach((x) => used.add(x.t.key));
        return shown.length || rest.length ? taskCard(k, shown, rest, i) : null;
      });
      // files the kernel offers that no turn made (session URLs, a file opened by search) stay reachable
      const loose = sel ? [] : items.filter((x) => !used.has(x.t.key));
      if (loose.length) body.unshift(h('div.task-files.loose', loose.map((x) => fileRow(x))));
    }
    if (S.target && ![...items].some((x) => x.t.key === S.target.key)) body.unshift(fileRow({ t: S.target, a: null }));
    fill(railList, body);
    rail.classList.toggle('empty', !items.length && !S.target && !canBrowse);
    ui.wires();
    showPointed();
  }
  /* the search also reaches every file of the workspace (the kernel's ?all=1 listing), not only the rail's own */
  let canBrowse = false;
  const farSearch = debounce(async () => {
    const q = R.q;
    if (!canBrowse || q.length < 2) { R.far = null; R.farQ = ''; return; }
    const r = await store.api.targetsAll(q, 40).catch(() => null);
    if (q !== R.q) return;
    R.far = r ? r.targets : null; R.farQ = q;
    paintRail();
  }, 200);
  (async () => { const r = await store.api.targetsAll('', 1).catch(() => null); canBrowse = !!r; paintRail(); if (!S.target) load(); ui.wires(); })();
  /** Empty stage: a quiet pixel glyph with zero tutorial prose. */
  function emptyCard() {
    return h('div.stage-empty', icon('folderopen', 32));
  }

  /* ---------- frames */
  // A frame is good for exactly one registry record of its lens. That record carries lens.rev, the revision of the
  // lens's own files: editing view.js / view.html changes it, the signature no longer matches, and the frame is
  // mounted again (its view state — camera, sheet, scroll — comes back through stage:load.state).
  const sig = (l) => JSON.stringify(l);
  function makeFrame(lens, role) {
    const src = `${lens.base}${lens.entry || 'view.html'}?lens=${encodeURIComponent(lens.id)}${lens.rev ? '&rev=' + encodeURIComponent(lens.rev) : ''}`;
    const el = h('iframe.lens-frame', { src, title: lens.name || lens.id, allow: 'fullscreen; clipboard-read; clipboard-write' });
    const f = { el, lensId: lens.id, sig: sig(lens), ready: false, role, last: null, info: null };
    el.addEventListener('load', () => { hookPointer(el); hookSync(f); });
    f.timer = setTimeout(() => { if (!f.ready && S.frames.includes(f)) { showErr(`${lens.id} · stage:ready`); report(false, `lens ${lens.id} never sent stage:ready`); } }, 15000);
    return f;
  }
  // compare: the current version underneath, the previous one on top, uncovered left of the divider
  const swipeBar = h('div.swipe-bar', h('button.swipe-grip', h('i.l'), h('i.r')));
  const tagPrev = h('span.swipe-tag.prev', '前'), tagCur = h('span.swipe-tag.cur', '后');
  tip(swipeBar.firstChild, () => h('div.tip-text', '拖动分界'));
  function mount(lens) {
    const want = S.compare ? ['cur', 'prev'] : ['cur'];
    const ok = S.frames.length === want.length && S.frames.every((f, i) => f.lensId === lens.id && f.sig === sig(lens) && f.role === want[i]);
    if (ok) return;
    for (const f of S.frames) { clearTimeout(f.timer); f.el.remove(); }
    S.frames = want.map((r) => makeFrame(lens, r));
    frameHost.classList.toggle('swipe', S.compare);
    fill(frameHost, S.frames.map((f) => h(`div.frame-cell.${f.role}`, f.el)), S.compare ? [swipeBar, tagPrev, tagCur] : null);
    applySplit();
    skel.hidden = false;
  }
  function barHeight() {
    const f = curFrame();
    try { const b = f?.el.contentDocument?.querySelector('.lt-bar'); if (b) return Math.round(b.getBoundingClientRect().bottom); } catch { /* cross-origin */ }
    return 0;
  }
  function applySplit() {
    if (!S.compare) return;
    const cell = frameHost.querySelector('.frame-cell.prev');
    const W = frameHost.clientWidth || 1;
    const x = Math.round(W * S.split);
    const top = barHeight();
    if (cell) cell.style.clipPath = `inset(${top}px ${W - x}px 0 0)`;
    swipeBar.style.left = x + 'px';
    swipeBar.style.top = top + 'px';
    tagPrev.style.top = tagCur.style.top = top + 8 + 'px';
  }
  // drag: the frames stop taking the pointer while dragging, so the moves reach this document wherever they go
  swipeBar.firstChild.addEventListener('pointerdown', (e) => {
    e.preventDefault();
    frameHost.classList.add('dragging');
    const mv = (ev) => { const r = frameHost.getBoundingClientRect(); S.split = clamp((ev.clientX - r.left) / r.width, 0.02, 0.98); applySplit(); };
    const up = () => { window.removeEventListener('pointermove', mv, true); window.removeEventListener('pointerup', up, true); frameHost.classList.remove('dragging'); };
    window.addEventListener('pointermove', mv, true); window.addEventListener('pointerup', up, true);
  });
  new ResizeObserver(() => applySplit()).observe(frameHost);
  /** Compare: scrolling one side scrolls the same element on the other (same lens = same DOM shape). */
  function hookSync(f) {
    let doc; try { doc = f.el.contentDocument; void doc.body; } catch { return; }
    if (!doc || doc.__hbSync) return;
    doc.__hbSync = true;
    const mark = () => { S.driver = f; };
    for (const ev of ['wheel', 'pointerdown', 'keydown']) doc.addEventListener(ev, mark, true);
    doc.addEventListener('scroll', (ev) => {
      if (!S.compare || S.driver !== f) return;
      const other = S.frames.find((x) => x !== f);
      let od; try { od = other?.el.contentDocument; } catch { return; }
      if (!od) return;
      const src = ev.target === doc ? doc.scrollingElement : ev.target;
      const path = [];
      for (let el = src; el && el !== doc.documentElement && el.parentElement; el = el.parentElement) path.unshift([...el.parentElement.children].indexOf(el));
      let dst = src === doc.scrollingElement ? od.scrollingElement : od.documentElement;
      if (src !== doc.scrollingElement) for (const i of path) dst = dst?.children?.[i];
      if (!dst) return;
      dst.scrollTop = src.scrollTop; dst.scrollLeft = src.scrollLeft;
    }, true);
  }
  function send(f, msg) {
    if (!f || !f.ready || !f.el.contentWindow) return false;
    f.el.contentWindow.postMessage({ hb: 1, ...msg }, '*');
    return true;
  }
  const curFrame = () => S.frames.find((f) => f.role === 'cur') || null;

  /* ---------- stage:load */
  function versionAt(at) {
    const t = S.target;
    const tch = touching(t);
    const cur = [...tch].reverse().find((s) => at == null || s.n <= at) || null;
    const curFile = cur && cur.files.find((f) => samePath(f.path, t.path));
    const before = cur ? [...tch].reverse().find((s) => {
      const f = s.files.find((x) => samePath(x.path, t.path));
      return s.n < cur.n && f && f.change !== 'D' && !(f.sha && curFile?.sha && f.sha === curFile.sha);
    }) : null;
    const beforeFile = before && before.files.find((f) => samePath(f.path, t.path));
    return { cur, curFile, before, beforeFile };
  }
  function buildLoad(role) {
    const t = S.target;
    const head = headStep();
    let at = S.viewStep ?? (head ? head.n : null);
    let live = S.viewStep == null;
    let url, prev = null, size = t.size, mtime = t.mtime;
    if (t.kind === 'file') {
      let v = versionAt(at);
      if (role === 'prev') {
        if (v.before) { at = v.before.n; live = false; v = versionAt(at); } else { at = null; }
      }
      url = live ? t.kernelUrl || store.api.fsUrl(t.path, 'live') : store.api.fsUrl(t.path, at);
      if (v.cur) {
        if (v.before && v.curFile?.change !== 'A' && !snapless(v.beforeFile)) prev = { url: store.api.fsUrl(t.path, v.before.n), step: v.before.n };
        if (v.curFile && v.curFile.size != null) size = v.curFile.size;
        if (!live) mtime = v.cur.ts;
      }
    } else url = t.src;
    const st = at == null ? null : store.steps.find((s) => s.n === at) || null;
    const lid = S.frames[0]?.lensId;
    return {
      type: 'stage:load',
      target: { kind: t.kind, path: t.path, name: t.name, ext: t.ext, url, size, mtime },
      step: { n: at, label: st?.label || '', ts: st?.ts || null, live },
      prev: role === 'prev' ? null : prev,
      annotations: role === 'prev' ? [] : annotationsFor(),
      state: S.states.get(stateKey(lid)) ?? null,
      mode: { annotate: S.annotate && role === 'cur' },
      theme: 'light',
      chrome: 'compact',
      tokens: tokens(),
    };
  }
  /** Reviewing a step whose bytes of this file were never kept: a picture of "nothing kept", not an error, and the
   *  lens is not asked to load bytes that do not exist. The kernel says so in resolve().stored; without that field the
   *  step record (no sha) is the hint, and a 404 from the lens is the last word (see stage:rendered). */
  function showNoSnap(on) {
    S.noSnap = !!on;
    noSnap.hidden = !S.noSnap;
    frameHost.classList.toggle('nosnap', S.noSnap);
  }
  async function snapGap(t, at) {
    if (!t || t.kind !== 'file' || at == null) return false;
    const r = await store.api.resolve(t.path, at).catch(() => null);
    return r && typeof r.stored === 'boolean' ? !r.stored && r.exists !== false : snapless(versionAt(at).curFile);
  }
  function sendLoads() {
    if (S.noSnap) return;
    for (const f of S.frames) {
      if (!f.ready) continue;
      const msg = buildLoad(f.role);
      f.last = msg;
      f.pendingRender = true;
      send(f, msg);
    }
  }
  function load() {
    S.info = null;
    const t = S.target, at = S.viewStep;
    const reviewing = !!t && t.kind === 'file' && at != null;
    if (!reviewing) showNoSnap(false);
    paintBar(); paintTimeline(); paintRail();
    if (!t) {
      for (const f of S.frames) { clearTimeout(f.timer); f.el.remove(); }
      S.frames = [];
      fill(frameHost, emptyCard());
      clearErr();
      skel.hidden = true;
      report(true, null);
      return;
    }
    const lens = currentLens();
    if (!lens) { showErr('no lens'); report(false, 'no lens'); return; }
    if (!reviewing) { mount(lens); sendLoads(); return; }
    // reviewing: first ask whether that version exists at all
    snapGap(t, at).then((gap) => {
      if (S.target !== t || S.viewStep !== at) return;
      showNoSnap(gap);
      if (gap) { S.compare = false; skel.hidden = true; clearErr(); paintTimeline(); report(true, null); }
      mount(lens);
      sendLoads();
    });
  }
  function showErr(text) {
    skel.hidden = true;
    let e = view.querySelector('.stage-err');
    if (!e) { e = h('div.stage-err.ngo-box', icon('warning', 32), h('span')); view.append(e); }
    e.querySelector('span').textContent = text;
  }
  function clearErr() { view.querySelector('.stage-err')?.remove(); }

  /* ---------- messages from lenses */
  window.addEventListener('message', (e) => {
    const m = e.data;
    if (!m || m.hb !== 1 || typeof m.type !== 'string') return;
    const f = S.frames.find((x) => x.el.contentWindow === e.source);
    if (!f) return;
    switch (m.type) {
      case 'stage:ready':
        f.ready = true; clearTimeout(f.timer);
        if (S.noSnap) { skel.hidden = true; break; }
        { const msg = buildLoad(f.role); f.last = msg; f.pendingRender = true; send(f, msg); }
        break;
      case 'stage:rendered':
        if (f.last && m.step != null && f.last.step.n != null && m.step !== f.last.step.n) break; // stale
        f.pendingRender = false;
        if (!S.frames.some((x) => x.pendingRender)) skel.hidden = true;
        if (m.ok === false && S.viewStep != null && /\b404\b/.test(String(m.error || ''))) { clearErr(); showNoSnap(true); }
        else if (m.ok === false) showErr(m.error || 'render failed'); else clearErr();
        if (f.role === 'cur') { S.info = m.info || null; paintTimeline(); }
        if (f.role === 'cur' && S.pendingFocus) { send(f, { type: 'stage:focus', ...S.pendingFocus }); S.pendingFocus = null; }
        if (S.compare) setTimeout(applySplit, 30);
        if (f.role === 'cur') report(m.ok !== false || S.noSnap, m.ok === false && !S.noSnap ? m.error || 'render failed' : null);
        break;
      case 'stage:select':
        if (f.role !== 'cur') break;
        S.sel = freeze(m, f);
        showPinKey();
        break;
      case 'stage:annotate':
        if (f.role !== 'cur') break;
        S.sel = freeze(m, f);
        askNote();
        break;
      case 'stage:state':
        if (S.target && f.role === 'cur') S.states.set(stateKey(f.lensId), m.state);
        break;
      default: break;
    }
  });
  /** A point someone made on the artefact, frozen with what it was made on: the target and the step this frame was
   *  showing at that moment (what the host itself loaded into it), not whatever the stage shows when the note is
   *  confirmed later. */
  function freeze(m, f) {
    const st = f.last?.step || null;
    return { ...m, lens: f.lensId, at: { target: S.target, step: st && !st.live ? st.n ?? null : null, live: !st || !!st.live } };
  }
  function report(ok, error) {
    if (S.readyReported) return;
    S.readyReported = true;
    window.__HB_STAGE_READY = { ok: !!ok, lens: S.frames[0]?.lensId || null, step: curFrame()?.last?.step?.n ?? null, error: error || null };
    ui.stageReady?.();
  }

  /* ---------- pointer tracking inside (same-origin) lens frames, for the pin key position */
  function hookPointer(iframe, ox = 0, oy = 0, depth = 0) {
    let w;
    try { w = iframe.contentWindow; void w.document; } catch { return; }
    const onDown = (ev) => {
      const r = iframe.getBoundingClientRect();
      const vr = view.getBoundingClientRect();
      S.lastPt = { x: r.left - vr.left + ev.clientX + ox, y: r.top - vr.top + ev.clientY + oy, t: Date.now() };
    };
    try { w.addEventListener('pointerdown', onDown, true); } catch { return; }
    if (depth > 2) return;
    const scan = () => {
      try { for (const inner of w.document.querySelectorAll('iframe')) if (!inner.__hbHooked) { inner.__hbHooked = true; inner.addEventListener('load', () => hookInner(inner)); hookInner(inner); } } catch { /* cross-origin */ }
    };
    const hookInner = (inner) => {
      let iw; try { iw = inner.contentWindow; void iw.document; } catch { return; }
      try {
        iw.addEventListener('pointerdown', (ev) => {
          const r = inner.getBoundingClientRect();
          const outer = iframe.getBoundingClientRect();
          const vr = view.getBoundingClientRect();
          const sx = r.width / (inner.clientWidth || r.width) || 1;
          S.lastPt = { x: outer.left - vr.left + r.left + ev.clientX * sx, y: outer.top - vr.top + r.top + ev.clientY * sx, t: Date.now() };
        }, true);
      } catch { /* ignore */ }
    };
    scan();
    try { new w.MutationObserver(scan).observe(w.document, { childList: true, subtree: true }); } catch { /* ignore */ }
  }
  function pointPos() {
    const vr = view.getBoundingClientRect();
    if (S.lastPt && Date.now() - S.lastPt.t < 4000) return { x: clamp(S.lastPt.x, 12, vr.width - 12), y: clamp(S.lastPt.y, 12, vr.height - 12) };
    return { x: vr.width / 2, y: vr.height / 2 };
  }
  function showPinKey() {
    const p = pointPos();
    pinKey.hidden = false;
    pinKey.style.left = p.x + 'px'; pinKey.style.top = p.y + 'px';
    pinKey.classList.remove('ngo-pop'); void pinKey.offsetWidth; pinKey.classList.add('ngo-pop');
    clearTimeout(S.pinTimer);
    S.pinTimer = setTimeout(() => { pinKey.hidden = true; }, 9000);
  }
  tip(pinKey, () => S.sel ? kv([['locator', S.sel.locator], S.sel.excerpt ? ['excerpt', String(S.sel.excerpt).slice(0, 100)] : null]) : null);
  // after a click the key flips to a check for a moment (the picture says "carried", no words needed)
  pinKey.onclick = async () => {
    hideTip(); clearTimeout(S.pinTimer);
    await carry(S.sel, '');
    fill(pinKey, icon('check', 16), h('span', '已引用')); pinKey.classList.add('done'); pinKey.hidden = false;
    pinKey.classList.remove('ngo-pop'); void pinKey.offsetWidth; pinKey.classList.add('ngo-pop');
    S.pinTimer = setTimeout(() => { pinKey.hidden = true; pinKey.classList.remove('done'); fill(pinKey, icon('bookmark', 16), h('span', '引用')); }, 2600);
  };

  let noteOutsideOff = null;
  function askNote() {
    noteOutsideOff?.();
    const p = pointPos();
    const sel = S.sel; // this note is about that point, whatever is selected or shown by the time it is confirmed
    const inp = h('input.note-in', { spellcheck: false });
    const done = (keep) => {
      noteOutsideOff?.(); noteOutsideOff = null;
      notePop.hidden = true;
      if (keep) carry(sel, inp.value.trim());
    };
    const onOutside = (ev) => {
      if (notePop.hidden || notePop.contains(ev.target)) return;
      done(false);
    };
    document.addEventListener('pointerdown', onOutside, true);
    noteOutsideOff = () => document.removeEventListener('pointerdown', onOutside, true);
    inp.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter' && !ev.isComposing && ev.keyCode !== 229) { ev.preventDefault(); done(true); }
      if (ev.key === 'Escape') { ev.preventDefault(); ev.stopPropagation(); done(false); }
    });
    fill(notePop, h('span.ref-pin'), inp, h('button.ngo-btn.primary.note-ok', { onclick: () => done(true) }, icon('check', 16), h('span', '确定')));
    inp.placeholder = '批注…';
    notePop.hidden = false;
    notePop.style.left = clamp(p.x - 20, 8, view.clientWidth - 300) + 'px';
    notePop.style.top = clamp(p.y + 18, 8, view.clientHeight - 60) + 'px';
    notePop.classList.remove('ngo-pop'); void notePop.offsetWidth; notePop.classList.add('ngo-pop');
    setTimeout(() => inp.focus(), 0);
  }

  /** Carry a stage anchor back to the composer; in the Electron shell attach a capture of the stage around it. */
  async function carry(sel, note) {
    const f = curFrame();
    const at = sel?.at || { target: S.target, step: f?.last?.step?.live ? null : f?.last?.step?.n ?? null, live: !!f?.last?.step?.live };
    const tgt = at.target;
    if (!sel || !tgt) return;
    const ref = {
      path: tgt.kind === 'file' ? tgt.path : tgt.src, step: at.step,
      lens: sel.lens, locator: sel.locator || '', anchor: sel.anchor ?? null, excerpt: sel.excerpt || '',
    };
    if (note) ref.note = note;
    // the picture is only taken while the stage still shows what the point was made on
    const nowStep = f?.last?.step?.live ? null : f?.last?.step?.n ?? null;
    const sameView = !!S.target && S.target.key === tgt.key && nowStep === at.step;
    if (sameView && window.hbShell && typeof window.hbShell.capture === 'function') {
      try {
        const p = pointPos();
        const vr = view.getBoundingClientRect();
        const w = Math.min(420, vr.width), hh = Math.min(280, vr.height);
        const rect = { x: Math.round(vr.left + clamp(p.x - w / 2, 0, vr.width - w)), y: Math.round(vr.top + clamp(p.y - hh / 2, 0, vr.height - hh)), width: Math.round(w), height: Math.round(hh) };
        pinKey.style.visibility = 'hidden';
        const bytes = await window.hbShell.capture(rect);
        pinKey.style.visibility = '';
        if (bytes && bytes.byteLength) {
          const blob = new Blob([bytes], { type: 'image/png' });
          ref._thumb = URL.createObjectURL(blob);
          const up = await store.api.upload(`anchor-${Date.now()}.png`, bytes, 'image/png').catch(() => null);
          if (up && up.path) ref.image = up.path;
        }
      } catch (e) { console.warn('[stage] capture', e); }
    }
    ui.chat.addRef(ref);
    pushAnnotations();
  }

  /* ---------- annotations shown on the artefact: composer drafts + sent refs on this target + a hovered decision */
  function annotationsFor() {
    const t = S.target;
    if (!t) return [];
    const hit = (r) => { const rp = r.path || r.url; return t.kind === 'file' ? samePath(rp, t.path) : rp === t.src; };
    const out = [];
    for (const e of store.entries) {
      if (!(e.refs || []).length || e.kind === 'worklog') continue;
      (e.refs || []).forEach((r, i) => { if (r && hit(r) && r.locator) out.push({ id: `e${e.seq}.${i}`, locator: r.locator, anchor: r.anchor ?? null, note: r.note || r.excerpt || e.text, from: e.from, state: e.state === 'resolved' ? 'resolved' : 'open' }); });
    }
    const drafts = ui.chat?.refs?.() || [];
    drafts.forEach((r, i) => { if (hit(r) && r.locator) out.push({ id: `d${i}`, locator: r.locator, anchor: r.anchor ?? null, note: r.note || '', from: 'you', state: 'open' }); });
    if (S.temp && hit(S.temp.ref)) out.push({ id: `w${S.temp.seq}`, locator: S.temp.ref.locator, anchor: S.temp.ref.anchor ?? null, note: S.temp.text, from: S.temp.from, state: 'open' });
    return out;
  }
  function pushAnnotations() { const f = curFrame(); send(f, { type: 'stage:annotations', annotations: annotationsFor() }); }

  /* ---------- top bar: the artefact's name, live / reviewing, lens switch, annotate */
  function paintBar() {
    const t = S.target;
    stageBar.hidden = S.mode === 'browser' || !t;
    if (!t) return;
    const lens = currentLens();
    const reviewing = S.viewStep != null;
    fill(nameEl, lens ? lensIcon(lens, 16) : null, h('span.sb-title', t.name),
      h(`span.sb-state${reviewing ? '.review' : '.live'}`, h(reviewing ? 'span.review-dot' : 'span.live-dot'), reviewing ? `回看 #${S.viewStep}` : '实时'));
    fill(lensBtn, lens ? lensIcon(lens, 16) : null, h('span.sb-lens-name', '视图'), h('span.caret-t', '▾'));
    lensBtn.hidden = candidates(lensList(), t).length < 2;
    annBtn.setAttribute('aria-pressed', S.annotate ? 'true' : 'false');
    annBtn.disabled = !t;
    paintLayout();
  }
  lensBtn.onclick = () => {
    const t = S.target;
    const cands = candidates(lensList(), t);
    const cur = currentLens();
    ui.menu(lensBtn, cands.map((l) => ({ node: h('span.menu-lens', lensIcon(l, 16), h('span', l.name || l.id)), on: l.id === cur?.id, act: () => { S.lensPick.set(t.key, l.id); S.forceLens = null; load(); } })));
  };
  annBtn.onclick = () => setAnnotate(!S.annotate);
  function setAnnotate(on) {
    S.annotate = on; paintBar();
    const f = curFrame(); send(f, { type: 'stage:mode', annotate: on });
    view.classList.toggle('annotating', on);
  }

  /* ---------- timeline: one cell per step, colour = the seat that changed it */
  function stepTip(s, isCur) {
    const files = (s.files || []).filter(Boolean);
    const ch = isCur && S.info?.changes ? S.info.changes : null;
    return h('div.step-tip',
      h('div.stt-who', s.seat ? avatar(s.seat, store.label(s.seat), { size: 20 }) : h('span.av.ghost'), h('span', s.seat ? store.label(s.seat) : s.cause || '—'), h('span.stt-n', '#' + s.n)),
      h('div.stt-files', files.slice(0, 6).map((f) => h('div.stt-f', h(`i.c-${f.change}`), h('span', basename(f.path)))), files.length > 6 ? h('div.stt-more', '…') : null),
      ch ? h('div.stt-chg', h('span.a', '+' + (ch.added ?? 0)), h('span.c', '~' + (ch.changed ?? 0)), h('span.r', '-' + (ch.removed ?? 0))) : null,
      h('div.stt-ts', fmtTime(s.ts)));
  }
  function paintTimeline(autoScroll = false) {
    const steps = store.steps;
    timeline.hidden = S.mode === 'browser' || (!S.target && !steps.some((s) => !s.baseline));
    const head = headStep();
    const cur = S.viewStep ?? head?.n;
    const tch = new Set(touching(S.target).map((s) => s.n));
    const ch = S.info?.changes || null;
    const existing = new Map([...tlTrack.querySelectorAll('.tl-cell')].map((el) => [Number(el.dataset.n), el]));
    const nodes = steps.map((s) => {
      const isCur = s.n === cur;
      let c = existing.get(s.n);
      if (!c) {
        c = h('button.tl-cell', { dataset: { n: s.n } });
        tip(c, () => stepTip(store.steps.find((x) => x.n === s.n) || s, s.n === (S.viewStep ?? headStep()?.n)), { delay: 120 });
      }
      c.className = `tl-cell${isCur ? ' cur' : ''}${s.n === head?.n ? ' head' : ''}${isCur && S.viewStep != null ? ' review' : ''}${tch.has(s.n) ? ' touch' : ''}${s.seat ? '' : ' noseat'}${S.hintSeat && s.seat === S.hintSeat ? ' hint' : ''}`;
      if (s.seat) c.style.setProperty('--seat', seatColor(s.seat)); else c.style.removeProperty('--seat');
      const wantChg = isCur && ch ? h('span.tl-chg', ch.added ? h('i.a') : null, ch.changed ? h('i.c') : null, ch.removed ? h('i.r') : null) : null;
      const oldChg = c.querySelector('.tl-chg');
      if (wantChg) { if (oldChg) oldChg.replaceWith(wantChg); else c.append(wantChg); }
      else if (oldChg) oldChg.remove();
      return c;
    });
    const orderChanged = nodes.length !== tlTrack.children.length || nodes.some((n, i) => tlTrack.children[i] !== n);
    if (orderChanged) fill(tlTrack, nodes);
    liveBtn.hidden = S.viewStep == null;
    cmpBtn.setAttribute('aria-pressed', S.compare ? 'true' : 'false');
    const v = S.target ? versionAt(S.viewStep ?? head?.n) : {};
    cmpBtn.disabled = !S.target || !v.before || snapless(v.beforeFile) || S.noSnap;
    cmpBtn.hidden = cmpBtn.disabled;
    if (autoScroll) {
      const curEl = tlTrack.querySelector('.tl-cell.cur');
      if (curEl) tlTrack.scrollLeft = Math.max(0, curEl.offsetLeft - tlTrack.clientWidth / 2);
    }
  }
  // click / drag to scrub
  let scrubbing = false;
  const cellAt = (x, y) => document.elementFromPoint(x, y)?.closest?.('.tl-cell');
  tlTrack.ondblclick = (e) => {
    const cell = e.target.closest('.tl-cell') || cellAt(e.clientX, e.clientY);
    if (!cell) return;
    const n = Number(cell.dataset.n);
    toggleWindow('step', () => ui.openWindow('step', cell, { n }), (w) => w._stepN === n);
  };
  tlTrack.addEventListener('pointerdown', (e) => { const c = cellAt(e.clientX, e.clientY); if (!c) return; scrubbing = true; tlTrack.setPointerCapture(e.pointerId); review(Number(c.dataset.n)); });
  tlTrack.addEventListener('pointermove', rafThrottle((e) => {
    if (!scrubbing) return;
    const r = tlTrack.getBoundingClientRect();
    const c = cellAt(clamp(e.clientX, r.left + 2, r.right - 2), r.top + r.height / 2);
    if (c && Number(c.dataset.n) !== (S.viewStep ?? headStep()?.n)) review(Number(c.dataset.n));
  }));
  tlTrack.addEventListener('pointerup', () => { scrubbing = false; });
  liveBtn.onclick = () => { S.viewStep = null; load(); };
  cmpBtn.onclick = () => { S.compare = !S.compare; load(); };

  /** Look at step n — explicitly, so its stored snapshot is what is shown, also when n is the newest step (the file
   *  on disk may have moved on since without a new step). Only the "back to live" key returns to the live file. */
  function review(n) {
    setMode('files');
    S.viewStep = n;
    const st = store.steps.find((s) => s.n === n);
    if (S.target && S.target.kind === 'file' && st) {
      const existed = touching(S.target).some((s) => s.n <= n);
      if (!existed && st.files && st.files.length) S.target = normTarget(st.files.find((f) => f.change !== 'D') || st.files[0]);
    } else if (!S.target && st && st.files?.length) S.target = normTarget(st.files[0]);
    load();
  }

  /* ---------- open / follow */
  function open(raw, { step = undefined, lens = null } = {}) {
    let t = normTarget(raw);
    if (!t) return;
    setMode('files');
    const known = store.targets.map(normTarget).find((x) => x && x.key === t.key);
    if (known) t = known;
    if (lens && lensById(lens)) S.lensPick.set(t.key, lens);
    if (step !== undefined) S.viewStep = step;
    const changed = !S.target || S.target.key !== t.key;
    S.target = t;
    if (changed) S.compare = false;
    ui.layout?.autoOpenStage?.();
    load();
  }
  function openRef(ref) {
    const raw = ref.path ? (isUrl(ref.path) ? { kind: 'url', url: ref.path } : ref.path) : ref.url;
    if (!raw) return;
    setMode('files');
    const t = normTarget(raw);
    // a reference that names a step is opened at that step's snapshot — never quietly turned into the live file
    const step = ref.step != null && t.kind === 'file' && Number.isFinite(Number(ref.step)) ? Number(ref.step) : null;
    S.pendingFocus = ref.locator || ref.anchor ? { locator: ref.locator, anchor: ref.anchor ?? null } : null;
    const same = S.target && S.target.key === t.key && S.viewStep === step;
    if (same && S.pendingFocus) { send(curFrame(), { type: 'stage:focus', ...S.pendingFocus }); S.pendingFocus = null; return; }
    open(raw, { step, lens: ref.lens });
  }
  /** Hovering a decision badge: focus explicit anchors (without hijacking the stage for generic steps). */
  function anchorHover(anchor, w) {
    clearTimeout(S.restoreTimer);
    clearTimeout(S.hoverFocusTimer);
    if (!anchor) {
      S.restoreTimer = setTimeout(() => {
        const had = S.temp; S.temp = null;
        if (S.hoverSaved) { const sv = S.hoverSaved; S.hoverSaved = null; S.target = sv.target; S.viewStep = sv.viewStep; load(); }
        else if (had) pushAnnotations();
      }, 350);
      return null;
    }
    if (anchor.ref) {
      if (!S.hoverSaved) S.hoverSaved = { target: S.target, viewStep: S.viewStep };
      S.temp = { ref: anchor.ref, seq: w.seq, text: w.text, from: w.from };
      const t = normTarget(anchor.ref.path || anchor.ref.url);
      if (!S.target || S.target.key !== t.key) {
        S.hoverFocusTimer = setTimeout(() => {
          if (!S.temp || S.temp.seq !== w.seq) return;
          S.target = t; S.viewStep = null;
          S.pendingFocus = { locator: anchor.ref.locator, anchor: anchor.ref.anchor ?? null };
          load();
        }, 160);
      } else {
        pushAnnotations();
        send(curFrame(), { type: 'stage:focus', locator: anchor.ref.locator, anchor: anchor.ref.anchor ?? null });
      }
      return annotationsFor().findIndex((a) => a.id === `w${w.seq}`) + 1 || null;
    }
    if (anchor.step != null) {
      const k = anchor.path ? pathKey(anchor.path) : '';
      for (const el of railList.querySelectorAll('[data-path]')) el.classList.toggle('hint', !!k && pathKey(el.dataset.path) === k);
      for (const c of tlTrack.querySelectorAll('.tl-cell')) c.classList.toggle('hint', Number(c.dataset.n) === anchor.step);
    }
    return null;
  }
  function hint(seat) {
    S.hintSeat = seat;
    for (const el of railList.querySelectorAll('.task-h, .art')) el.classList.toggle('hint', !!seat && el.dataset.seat === seat);
    for (const c of tlTrack.querySelectorAll('.tl-cell')) c.classList.toggle('hint', !!seat && store.steps.find((x) => x.n === Number(c.dataset.n))?.seat === seat);
  }

  /** Of these targets, the one most worth looking at (followRank; the earliest wins a tie). */
  function mostWorthLooking(targets) {
    let best = null;
    for (const t of targets) { const rank = t && followRank(lensList(), t); if (rank && (!best || rankDiff(rank, best.rank) > 0)) best = { t, rank }; }
    return best;
  }
  /** Of what a reply pointed at (paths, folders, web addresses), the one to put on stage: the most worth looking
   *  at, the reply's own order breaking ties. null while a folder it named has not reached the rail yet. */
  function pickPointed(paths) {
    const items = fileItems().filter((x) => x.t.path);
    const targets = [];
    for (const raw of paths) {
      if (isUrl(raw)) { targets.push(normTarget({ kind: 'url', url: raw })); continue; }
      const key = pathKey(raw);
      const exact = items.find((x) => pathKey(x.t.path) === key);
      const inside = exact ? [exact] : items.filter((x) => pathKey(x.t.path).startsWith(key + '/'));
      if (inside.length) targets.push(...inside.map((x) => x.t));
      else if (/\.[a-z0-9]{1,8}$/i.test(basename(raw))) targets.push(normTarget(raw)); // a file the rail does not list
    }
    return mostWorthLooking(targets)?.t || targets[0] || null;
  }
  function showPointed() {
    if (!S.pointed || !S.follow || S.viewStep != null || S.hoverSaved) return;
    const t = pickPointed(S.pointed);
    if (!t) return; // paintRail tries again once the rail has the folder's files
    S.pointed = null;
    open(t, { step: null });
  }
  /** What to put on stage when a session opens: what its newest turn pointed at, else the newest changed file a lens
   *  really renders, else the first thing the rail lists. */
  function newestWorthShowing(maxStep = null) {
    if (maxStep == null) for (const k of store.topology.tasks || []) {
      const t = (k.declared || []).length ? pickPointed(k.declared) : null;
      if (t) return t;
    }
    for (const s of [...store.steps].reverse()) {
      if (s.baseline || (maxStep != null && s.n > maxStep)) continue;
      const best = mostWorthLooking((s.files || []).filter((f) => f.change !== 'D').map(normTarget));
      if (best && best.rank[1] > 0) return best.t;
    }
    return store.targets[0] ? normTarget(store.targets[0]) : null;
  }
  function onNewStep(step) {
    paintTimeline(true);
    if (!step) return;
    if (S.viewStep != null || S.hoverSaved) { paintBar(); return; }
    const files = (step.files || []).filter((f) => f.change !== 'D');
    const touchesCur = S.target && S.target.kind === 'file' && files.some((f) => samePath(f.path, S.target.path));
    if (S.follow && !touchesCur) {
      // A newly written file takes the stage only when it is at least as much worth looking at as what is on it
      // (followRank): a picture replaces anything, a log never pushes a picture off.
      const best = mostWorthLooking(files.map(normTarget));
      const cur = S.target ? followRank(lensList(), S.target) : null;
      if (best && (!cur || (best.rank[1] > 0 && rankDiff(best.rank, cur) >= 0))) { S.target = best.t; S.compare = false; ui.layout?.autoOpenStage?.(); load(); return; }
    }
    if (files.length) ui.layout?.autoOpenStage?.();
    if (touchesCur || !S.target) load(); else paintBar();
  }
  root.addEventListener('dragover', (ev) => { if ([...(ev.dataTransfer?.types || [])].includes('Files')) { ev.preventDefault(); view.classList.add('dropping'); } });
  root.addEventListener('dragleave', (ev) => { if (!root.contains(ev.relatedTarget)) view.classList.remove('dropping'); });
  root.addEventListener('drop', (ev) => { view.classList.remove('dropping'); if (ev.dataTransfer?.files?.length) { ev.preventDefault(); ui.chat?.attachFiles?.(ev.dataTransfer.files); } });

  store.on('steps', onNewStep);
  store.on('targets', paintRail);
  store.on('state', paintRail);
  // the rail shows which turns are at work, not what they are saying: repaint when a turn starts or ends, not on
  // every streamed chunk (rebuilding every card and wire each frame kept a busy session's window at 84% CPU)
  let liveTurns = '';
  store.on('live', rafThrottle(() => {
    const sig = [...store.live.values()].map((L) => L.id + ':' + L.status).join(',');
    if (sig !== liveTurns) { liveTurns = sig; paintRail(); }
  }));
  store.on('entry', (e) => { if ((e.refs || []).length) pushAnnotations(); });
  // A reply that points at things puts the one most worth looking at on stage (pickPointed), unless the person is
  // looking back at an earlier step. A folder's files reach the rail a moment after the reply, so the request waits
  // until the rail has them.
  store.on('entry', (e) => {
    const pointed = [...(e.refs || []).map((r) => r.path || r.url), ...(e.data?.receipt?.artifact_paths || [])].filter(Boolean);
    if (pointed.length && e.data?.turn) { S.pointed = pointed; showPointed(); }
  });
  store.on('lenses', () => {
    paintRail();
    if (!S.target) return;
    const want = currentLens();
    const f = S.frames[0];
    if (!want || !f || f.lensId !== want.id || f.sig !== sig(want)) load(); else paintBar();
  });
  store.on('session-switched', () => {
    browser.reset();
    setMode('files');
    S.target = null; S.viewStep = null; S.compare = false; S.states.clear(); S.hoverSaved = null; S.temp = null;
    R.far = null; R.farQ = '';
    S.pointed = null;
    S.target = newestWorthShowing();
    store.api.targetsAll('', 1).then((r) => { canBrowse = !!r; paintRail(); }).catch(() => {});
    load();
  });

  /* ---------- initial target from deep link or the newest artefact a lens wants */
  (function initial() {
    const stepP = P.get('step');
    if (stepP != null && stepP !== '' && !Number.isNaN(Number(stepP))) { const n = Number(stepP); const head = headStep(); S.viewStep = head ? Math.min(n, head.n) : null; }
    const openP = P.get('open');
    let t = null;
    if (openP) t = store.targets.map(normTarget).find((x) => x.key === normTarget(openP).key) || normTarget(openP);
    else t = newestWorthShowing(S.viewStep);
    S.target = t;
    if (P.get('focus') && t) S.pendingFocus = { locator: P.get('focus'), anchor: null };
    if (P.get('compare') === '1') S.compare = true;
    view.classList.toggle('annotating', S.annotate);
    load();
  })();

  const api_ = { open, openRef, review, setMode, openBrowser, get mode() { return S.mode; }, setAnnotate, anchorHover, hint, carry, pushAnnotations, paintRail,
    get S() { return S; }, frames: () => S.frames, rail, view, setCompare: (on) => { S.compare = on; load(); }, setSplit: (x) => { S.split = x; applySplit(); } };
  if (window.hbShell?.headless) window.__HB_STAGE = api_; // test hook: automated shell runs only (see main.js)
  return api_;
}
