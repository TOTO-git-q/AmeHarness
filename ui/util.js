// Small DOM + formatting helpers shared by every module. No policy here: nothing knows a seat, harness, kind or lens id.

/** h('div.a.b#id', {attrs|on*|style|dataset}, ...children) */
export function h(sel, attrs, ...kids) {
  const m = /^([a-z0-9-]+)?((?:[.#][^.#]+)*)$/i.exec(sel) || [];
  const isSvg = SVG_TAGS.has(m[1]);
  const el = isSvg ? document.createElementNS(SVGNS, m[1]) : document.createElement(m[1] || 'div');
  for (const part of (m[2] || '').match(/[.#][^.#]+/g) || []) {
    if (part[0] === '.') el.classList.add(part.slice(1)); else el.id = part.slice(1);
  }
  if (attrs && (typeof attrs !== 'object' || attrs instanceof Node || Array.isArray(attrs))) { kids.unshift(attrs); attrs = null; }
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === 'style' && typeof v === 'object') { for (const [sk, sv] of Object.entries(v)) if (sv != null) el.style.setProperty(sk.startsWith('--') ? sk : sk.replace(/[A-Z]/g, (c) => '-' + c.toLowerCase()), sv); }
    else if (k === 'dataset') Object.assign(el.dataset, v);
    else if (k === 'class') { for (const c of String(v).split(/\s+/)) if (c) el.classList.add(c); }
    else if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2), v);
    else if (k === 'html') el.innerHTML = v;
    else if (isSvg) el.setAttribute(k, v === true ? '' : v);
    else if (k in el && typeof v !== 'string') el[k] = v;
    else el.setAttribute(k, v === true ? '' : v);
  }
  add(el, kids);
  return el;
}
function add(el, kids) {
  for (const k of kids) {
    if (k == null || k === false) continue;
    if (Array.isArray(k)) add(el, k);
    else el.append(k instanceof Node ? k : document.createTextNode(String(k)));
  }
}
export const SVGNS = 'http://www.w3.org/2000/svg';
const SVG_TAGS = new Set(['svg', 'g', 'path', 'rect', 'circle', 'line', 'polyline', 'polygon', 'text', 'defs', 'clipPath', 'animateMotion', 'animate', 'mpath', 'use', 'pattern']);
export function fill(el, ...kids) { el.replaceChildren(); add(el, kids); return el; }

/* ---------------------------------------------------------------- identity colour: id hash -> palette of ngo vars */
// A fixed palette of the kit's candy colours. Which seat gets which is a hash of its id, never its name or role.
const SEAT_PALETTE = ['--ngo-pink-d', '--ngo-stat-blue', '--ngo-ok', '--ngo-amber', '--ngo-link-blue', '--ngo-rust', '--ngo-cyan-d', '--ngo-rose', '--ngo-ink-purple-d', '--ngo-orchid'];
export const HUMAN = 'you';
/** The statuses of a turn that is still going (the kernel's INFLIGHT): queued, starting, running, settling, or
 *  waiting for the workspace. The one list every view asks. */
export const IN_FLIGHT = new Set(['queued', 'starting', 'running', 'settling', 'waiting_workspace']);
export function hashStr(s) {
  let x = 2166136261;
  for (const c of String(s)) { x ^= c.codePointAt(0); x = Math.imul(x, 16777619); }
  return x >>> 0;
}
// Slots are claimed in hash order (open addressing), so the seats present never share a colour while each id still
// lands on its own hash slot whenever that slot is free.
const assigned = new Map();
export function assignSeatColors(ids) {
  assigned.clear();
  const taken = new Set();
  const order = [...new Set(ids)].filter((x) => x && x !== HUMAN).sort((a, b) => hashStr(a) - hashStr(b) || String(a).localeCompare(b));
  for (const id of order) {
    let k = hashStr(id) % SEAT_PALETTE.length;
    for (let i = 0; i < SEAT_PALETTE.length && taken.has(k); i++) k = (k + 1) % SEAT_PALETTE.length;
    taken.add(k);
    assigned.set(id, SEAT_PALETTE[k]);
  }
}
export function seatVar(id) {
  if (id === HUMAN) return '--ngo-jine-green';
  return assigned.get(id) || SEAT_PALETTE[hashStr(id) % SEAT_PALETTE.length];
}
export const seatColor = (id) => `var(${seatVar(id)})`;
/** Resolve a CSS var to a concrete colour (SVG presentation attributes accept var() too, but captures need real values). */
const cssCache = new Map();
export function cssVar(name) {
  if (cssCache.has(name)) return cssCache.get(name);
  const v = getComputedStyle(document.body).getPropertyValue(name).trim();
  if (v) cssCache.set(name, v);
  return v || '#4d23cf';
}
export const seatHex = (id) => cssVar(seatVar(id));

/** First visible glyph of a name, for the avatar block. */
export function glyph(name) {
  const s = String(name || '?').trim();
  return [...s][0]?.toUpperCase() || '?';
}

/* ---------------------------------------------------------------- formatting (only for hover bubbles and 2nd/3rd level) */
export function fmtNum(n) { if (n == null || n === '') return '—'; const x = Number(n); return Number.isFinite(x) ? x.toLocaleString('en-US') : String(n); }
export function fmtBytes(n) { if (n == null) return '—'; if (n < 1024) return n + ' B'; if (n < 1048576) return (n / 1024).toFixed(1) + ' KB'; if (n < 1073741824) return (n / 1048576).toFixed(1) + ' MB'; return (n / 1073741824).toFixed(2) + ' GB'; }
export function fmtTime(ts) {
  if (!ts) return '—';
  const d = new Date(ts);
  if (Number.isNaN(+d)) return String(ts);
  const p = (x) => String(x).padStart(2, '0');
  return `${d.getMonth() + 1}/${d.getDate()} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}
export function fmtDur(sec) {
  if (sec == null) return '—';
  sec = Math.max(0, Math.round(sec));
  if (sec < 60) return sec + 's';
  if (sec < 3600) return Math.floor(sec / 60) + 'm' + String(sec % 60).padStart(2, '0') + 's';
  return Math.floor(sec / 3600) + 'h' + String(Math.floor(sec / 60) % 60).padStart(2, '0') + 'm';
}
export const tsMs = (ts) => { const t = Date.parse(ts || ''); return Number.isNaN(t) ? null : t; };
export const basename = (p) => String(p || '').replace(/\\/g, '/').replace(/\/+$/, '').split('/').pop();
export const dirname = (p) => { const s = String(p || '').replace(/\\/g, '/'); const i = s.lastIndexOf('/'); return i > 0 ? s.slice(0, i) : ''; };
export const normPath = (p) => String(p || '').replace(/\\/g, '/');
export const pathKey = (p) => { const s = normPath(p); return /^[a-z]:\//i.test(s) ? s.toLowerCase() : s; };
export const samePath = (a, b) => a != null && b != null && pathKey(a) === pathKey(b);
export const isUrl = (s) => /^[a-z][a-z0-9+.-]*:\/\//i.test(String(s || ''));
/** A short display name: basename, middle-ellipsised. */
export function shortName(name, max = 14) {
  const s = String(name || '');
  if ([...s].length <= max) return s;
  const a = [...s];
  const dot = s.lastIndexOf('.');
  const ext = dot > 0 && s.length - dot <= 6 ? s.slice(dot) : '';
  const head = a.slice(0, Math.max(3, max - ext.length - 1)).join('');
  return head + '…' + ext;
}
export const clamp = (x, a, b) => Math.max(a, Math.min(b, x));
export const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
export function debounce(fn, ms) { let t = null; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; }
export function rafThrottle(fn) { let q = false; return (...a) => { if (q) return; q = true; requestAnimationFrame(() => { q = false; fn(...a); }); }; }

/** CommonMark opening code fence: up to 3 leading spaces, 3+ identical ` or ~; backtick info strings cannot contain `. */
export function openFence(line) {
  const m = /^( {0,3})(`{3,}|~{3,})(.*)$/.exec(String(line ?? ''));
  if (!m) return null;
  const indent = m[1].length;
  const char = m[2][0];
  const len = m[2].length;
  const info = m[3].trim();
  if (char === '`' && info.includes('`')) return null;
  const lang = info ? info.split(/\s+/)[0] : '';
  return { indent, char, len, info, lang };
}
/** CommonMark closing code fence: up to 3 leading spaces, same char, length >= opening fence, trailing whitespace only. */
export function isCloseFence(line, fence) {
  if (!fence) return false;
  const m = /^( {0,3})(`{3,}|~{3,})\s*$/.exec(String(line ?? ''));
  return !!(m && m[2][0] === fence.char && m[2].length >= fence.len);
}
/** Strip at most `indent` leading spaces from a line (CommonMark fence / container indentation rule). */
export function stripFenceIndent(line, indent) {
  const s = String(line ?? '');
  if (!indent || indent <= 0) return s;
  let n = 0;
  while (n < indent && s[n] === ' ') n++;
  return n ? s.slice(n) : s;
}

/** Split a seat's reply into what is shown and the marker lines the kernel turned into entries of their own:
 *  {body, markers:[{tag,text}]}. It mirrors the kernel's extraction exactly — only the marker `names` the kernel
 *  itself is configured with (state.markers) count, case-insensitively; lines inside fenced or indented code are
 *  left alone; a marker with nothing after it is not one. Any other bracketed word (`[INFO] started`) is ordinary
 *  text. With no names nothing is stripped. A person's own message never goes through this (see Store.shown). */
export function splitMarkers(text, names = []) {
  const src = String(text || '');
  const list = [...new Set((names || []).map((n) => String(n).toLowerCase()).filter(Boolean))].sort((a, b) => b.length - a.length);
  if (!list.length) return { body: src.trim(), markers: [] };
  const rx = new RegExp('^\\s{0,3}(?:[-*+>]\\s+)?\\[(' + list.map((n) => n.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|') + ')\\]\\s*(.*)$', 'i');
  const isCodeIndent = (l) => /^(?: {4}|\t)/.test(l);
  const lines = src.split(/\r?\n/);
  const body = [], markers = [];
  let fence = null;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (fence === null) {
      const f = openFence(line);
      if (f) { fence = f; body.push(line); continue; }
    } else {
      if (isCloseFence(line, fence)) fence = null;
      body.push(line);
      continue;
    }
    if (isCodeIndent(line)) { body.push(line); continue; }
    const m = rx.exec(line);
    if (m && m[2].trim()) { markers.push({ tag: m[1], text: m[2].trim() }); continue; }
    if (line === '' && body.length && body[body.length - 1] === '') {
      let prev = body.length - 1;
      while (prev >= 0 && body[prev] === '') prev--;
      let next = i + 1;
      while (next < lines.length && lines[next] === '') next++;
      if (!(prev >= 0 && isCodeIndent(body[prev]) && next < lines.length && isCodeIndent(lines[next]))) continue;
    }
    body.push(line);
  }
  const joined = body.join('\n');
  return { body: fence ? joined.replace(/^\s+/, '') : joined.trim(), markers };
}

/* ---------------------------------------------------------------- tiny event bus */
export class Bus {
  constructor() { this.m = new Map(); }
  on(t, fn) { if (!this.m.has(t)) this.m.set(t, new Set()); this.m.get(t).add(fn); return () => this.m.get(t).delete(fn); }
  emit(t, ...a) { for (const fn of this.m.get(t) || []) { try { fn(...a); } catch (e) { console.warn('[bus]', t, e); } } }
}

/* ---------------------------------------------------------------- icons: pixel images copied from the ngo asset library */
export function icon(name, size = 16, extra = {}) {
  return h('img.px-ico', { src: `/ui/img/${name}.png`, width: size, height: size, alt: '', draggable: false, ...extra });
}
/** Scale for a pixel image of natural size n in a `slot`: an integer multiple when it fits, else an integer fraction
 *  (n / k with k dividing n), so every output pixel is exactly one source pixel or k×k of them. */
export function pxScale(n, slot) {
  if (!n) return 1;
  if (n <= slot) return Math.max(1, Math.floor(slot / n));
  for (let k = 2; k <= n; k++) if (n % k === 0 && n / k <= slot) return 1 / k;
  return slot / n;
}
/** A pixel picture (any natural size) centred in a fixed square slot at an integer scale. */
export function pxImg(src, slot, cls = '') {
  const img = h('img.px-img', { src, alt: '', draggable: false });
  img.style.visibility = 'hidden';
  const fit = () => {
    const n = Math.max(img.naturalWidth, img.naturalHeight);
    const k = pxScale(n, slot);
    img.width = Math.round(img.naturalWidth * k); img.height = Math.round(img.naturalHeight * k);
    img.style.visibility = '';
  };
  if (img.complete && img.naturalWidth) fit(); else img.addEventListener('load', fit, { once: true });
  return h(`span.px-slot${cls ? '.' + cls : ''}`, { style: { width: slot + 'px', height: slot + 'px' } }, img);
}
