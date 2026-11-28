// Small DOM + formatting helpers shared by the three columns. No framework, no build.

/** h('div.cls#id', {attrs/on*}, ...children) */
export function h(sel, props, ...kids) {
  if (props == null || typeof props !== 'object' || props instanceof Node || Array.isArray(props)) { kids.unshift(props); props = {}; }
  const m = sel.match(/^([a-z0-9-]+)?((?:[.#][^.#]+)*)$/i);
  const el = document.createElement((m && m[1]) || 'div');
  if (m && m[2]) for (const part of m[2].match(/[.#][^.#]+/g)) {
    if (part[0] === '.') el.classList.add(part.slice(1)); else el.id = part.slice(1);
  }
  for (const [k, v] of Object.entries(props)) {
    if (v == null || v === false) continue;
    if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2).toLowerCase(), v);
    else if (k === 'class') el.className += (el.className ? ' ' : '') + v;
    else if (k === 'style' && typeof v === 'object') Object.assign(el.style, v);
    else if (k === 'dataset') Object.assign(el.dataset, v);
    else if (k === 'html') el.innerHTML = v;
    else if (k in el && typeof v !== 'string') el[k] = v;
    else el.setAttribute(k, v === true ? '' : v);
  }
  append(el, kids);
  return el;
}
function append(el, kids) {
  for (const k of kids) {
    if (k == null || k === false) continue;
    if (Array.isArray(k)) append(el, k);
    else el.append(k instanceof Node ? k : document.createTextNode(String(k)));
  }
}
export const $ = (s, r = document) => r.querySelector(s);
export const $$ = (s, r = document) => [...r.querySelectorAll(s)];

/** Replace children, keeping the scroll pinned to the bottom if it already was. */
export function swap(el, nodes, { stickBottom = false } = {}) {
  const atBottom = stickBottom && el.scrollHeight - el.scrollTop - el.clientHeight < 40;
  const top = el.scrollTop;
  el.replaceChildren(...[nodes].flat(Infinity).filter(Boolean));
  if (stickBottom && atBottom) el.scrollTop = el.scrollHeight;
  else el.scrollTop = top;
}

export const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

/** Tiny, safe markdown-ish: fenced code, inline code, bold, line breaks. */
export function rich(text) {
  const parts = String(text ?? '').split(/```[^\n]*\n?([\s\S]*?)```/g);
  return parts.map((p, i) => (i % 2
    ? `<pre class="code">${esc(p.replace(/\n$/, ''))}</pre>`
    : esc(p).replace(/`([^`\n]+)`/g, '<code>$1</code>').replace(/\*\*([^*\n]+)\*\*/g, '<b>$1</b>').replace(/\n/g, '<br>'))).join('');
}

export function fmtTokens(n) {
  if (n == null || Number.isNaN(n)) return '—';
  if (n < 1000) return String(Math.round(n));
  if (n < 100000) return (n / 1000).toFixed(1).replace(/\.0$/, '') + 'k';
  if (n < 1e6) return Math.round(n / 1000) + 'k';
  return (n / 1e6).toFixed(2).replace(/0$/, '') + 'M';
}
export function fmtDur(sec) {
  if (sec == null || Number.isNaN(sec)) return '—';
  sec = Math.max(0, Math.round(sec));
  if (sec < 60) return sec + 's';
  if (sec < 3600) return Math.floor(sec / 60) + 'm' + String(sec % 60).padStart(2, '0') + 's';
  if (sec < 86400) return Math.floor(sec / 3600) + 'h' + String(Math.floor((sec % 3600) / 60)).padStart(2, '0') + 'm';
  return Math.floor(sec / 86400) + 'd';
}
export function fmtTime(ts) {
  if (!ts) return '';
  const d = new Date(ts);
  if (Number.isNaN(+d)) return '';
  const p = (x) => String(x).padStart(2, '0');
  const today = new Date().toDateString() === d.toDateString();
  return (today ? '' : `${d.getMonth() + 1}/${d.getDate()} `) + `${p(d.getHours())}:${p(d.getMinutes())}`;
}
export function fmtBytes(n) {
  if (n == null) return '—';
  if (n < 1024) return n + ' B';
  if (n < 1024 ** 2) return (n / 1024).toFixed(1) + ' KB';
  return (n / 1024 ** 2).toFixed(1) + ' MB';
}
export const basename = (p) => String(p || '').replace(/[\\/]+$/, '').split(/[\\/]/).pop();
export const dirname = (p) => { const s = String(p || '').replace(/\\/g, '/'); const i = s.lastIndexOf('/'); return i > 0 ? s.slice(0, i) : ''; };

/** Stable identity colour per seat id: FNV-1a → golden-angle hue. Never keyed on model names. */
export function seatHue(id) {
  if (!id || id === 'you') return null;
  let x = 0x811c9dc5;
  for (const c of String(id)) { x ^= c.codePointAt(0); x = Math.imul(x, 0x01000193) >>> 0; }
  return Math.round((x * 137.508) % 360);
}
export function seatStyle(id) {
  const hue = seatHue(id);
  return hue == null ? '--seat-h:0;--seat-c:0' : `--seat-h:${hue};--seat-c:1`;
}

export function debounce(fn, ms) {
  let t;
  return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
}

/* ---------- non-blocking notices */
let toastHost;
export function toast(msg, kind = 'error', ms = 6500) {
  if (!toastHost) { toastHost = h('div.toasts'); document.body.append(toastHost); }
  const el = h('div.toast', { class: kind }, h('span.toast-msg', String(msg)), h('button.toast-x', { title: '关闭', onclick: () => el.remove() }, '×'));
  toastHost.append(el);
  if (kind === 'error') console.warn('[ui]', msg);
  setTimeout(() => el.classList.add('out'), ms);
  setTimeout(() => el.remove(), ms + 400);
  return el;
}
/** Wrap an async UI action: surface errors as a toast, never throw into the event loop. */
export async function guard(p, okMsg) {
  try { const r = await p; if (okMsg) toast(okMsg, 'ok', 2600); return r; }
  catch (e) { toast(e && e.message ? e.message : String(e)); return undefined; }
}

/** A click-away popover anchored under `anchor`. Returns {el, close}. */
export function popover(anchor, content, { align = 'left', cls = '' } = {}) {
  closePopovers();
  const el = h('div.popover', { class: cls }, content);
  document.body.append(el);
  const r = anchor.getBoundingClientRect();
  const w = el.offsetWidth, hgt = el.offsetHeight;
  let x = align === 'right' ? r.right - w : r.left;
  x = Math.max(8, Math.min(x, innerWidth - w - 8));
  let y = r.bottom + 4;
  if (y + hgt > innerHeight - 8) y = Math.max(8, r.top - hgt - 4);
  el.style.left = x + 'px'; el.style.top = y + 'px';
  const off = (e) => { if (!el.contains(e.target) && !anchor.contains(e.target)) close(); };
  const key = (e) => { if (e.key === 'Escape') close(); };
  function close() { el.remove(); document.removeEventListener('mousedown', off, true); document.removeEventListener('keydown', key, true); }
  el._close = close;
  setTimeout(() => { document.addEventListener('mousedown', off, true); document.addEventListener('keydown', key, true); });
  return { el, close };
}
export function closePopovers() { for (const p of $$('.popover')) p._close ? p._close() : p.remove(); }

/** Modal dialog. Returns {el, close}. */
export function modal(title, body, { wide = false, onClose } = {}) {
  const close = () => { back.remove(); document.removeEventListener('keydown', key, true); onClose && onClose(); };
  const key = (e) => { if (e.key === 'Escape') { e.stopPropagation(); close(); } };
  const box = h('div.modal', { class: wide ? 'wide' : '' },
    h('div.modal-head', h('span.modal-title', title), h('button.icon-btn', { title: '关闭 (Esc)', onclick: close }, '×')),
    h('div.modal-body', body));
  const back = h('div.modal-back', { onmousedown: (e) => { if (e.target === back) close(); } }, box);
  document.body.append(back);
  document.addEventListener('keydown', key, true);
  return { el: box, close };
}

/** Two-step confirm on a button: first click arms it, second within 4s fires. */
export function armed(btn, label, fn) {
  let t = null;
  const orig = btn.textContent;
  btn.addEventListener('click', (e) => {
    e.stopPropagation();
    if (btn.classList.contains('armed')) { clearTimeout(t); btn.classList.remove('armed'); btn.textContent = orig; fn(); return; }
    btn.classList.add('armed'); btn.textContent = label;
    t = setTimeout(() => { btn.classList.remove('armed'); btn.textContent = orig; }, 4000);
  });
  return btn;
}

/** replaceChildren that skips null/false/undefined (plain replaceChildren would print "null"). */
export function fill(el, ...kids) {
  el.replaceChildren(...kids.flat(Infinity).filter((k) => k != null && k !== false).map((k) => (k instanceof Node ? k : String(k))));
  return el;
}

/** Keep a scroll container pinned to its bottom while the user hasn't scrolled away — across repaints and resizes.
 *  Returns stick(force?) to call after re-rendering its children. */
export function autoStick(el) {
  let pinned = true;
  el.addEventListener('scroll', () => { pinned = el.scrollHeight - el.scrollTop - el.clientHeight < 48; }, { passive: true });
  new ResizeObserver(() => { if (pinned) el.scrollTop = el.scrollHeight; }).observe(el);
  return (force) => { if (force) pinned = true; if (pinned) el.scrollTop = el.scrollHeight; };
}
