// Second-level floating windows: full .ngo-window chrome, draggable, one active at a time (mint bezel + hard
// shadow), the rest grey without shadow. They pop out of the thing that was clicked (ngo-open). Esc closes the top.
import { h, fill, clamp, icon } from './util.js';
import { hideTip } from './tip.js';
import { toast } from './toast.js';

const wins = []; // bottom -> top
const winListeners = new Set();
let host = null;

export function initWindows(el) {
  host = el;
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' || e.defaultPrevented) return;
    const insp = document.querySelector('#inspector.open');
    if (insp) { insp.dispatchEvent(new CustomEvent('hb-close')); e.preventDefault(); return; }
    const top = wins[wins.length - 1];
    if (top) { e.preventDefault(); top.close(); }
  });
}
export const openWins = () => wins.slice();
export function findWin(id) { return wins.find((w) => w.id === id) || null; }
export function onWinChange(fn) {
  winListeners.add(fn);
  return () => winListeners.delete(fn);
}
function notifyWinChange() {
  for (const fn of winListeners) fn();
}
export function toggleWindow(id, openFn, matchFn = null) {
  const w = findWin(id);
  if (w && (!matchFn || matchFn(w))) { w.close(); return null; }
  return openFn();
}

function activate(w) {
  const i = wins.indexOf(w);
  if (i >= 0) wins.splice(i, 1);
  wins.push(w);
  wins.forEach((x, k) => { x.el.style.zIndex = 100 + k; x.el.classList.toggle('inactive', x !== w); });
}

/**
 * openWindow({id, title, icon, body:Node, origin:Element, w, h, at:{x,y}|'center'|'near', onClose})
 * Re-opening an id brings it to the front and replaces its body.
 * w.own(fn): register a clean-up (a store unsubscription, a timer) for the content now in the window. Every such
 * clean-up runs when the window goes away — the close button, Escape, closeAll, a programmatic close — and also when
 * the same id is opened again and its content replaced. onClose runs only when the window really closes.
 */
export function openWindow(o) {
  let w = findWin(o.id);
  if (w) {
    w.dispose(); // the content being replaced lets go of everything it subscribed to
    if (o.body) fill(w.bodyEl, o.body);
    if (o.title) w.titleEl.textContent = o.title;
    Object.assign(w, o.meta);
    activate(w);
    pop(w.el, o.origin);
    if (o.meta) notifyWinChange();
    return w;
  }
  const titleEl = h('span.ngo-title', o.title || '');
  const closeBtn = h('button.ngo-winbtn.close', { title: '' });
  const bar = h('div.ngo-titlebar', o.icon ? h('img', { src: `/ui/img/${o.icon}.png`, width: 16, height: 16, alt: '' }) : null, titleEl, o.noClose ? null : h('div.ngo-winbtns', closeBtn));
  const bodyEl = h(`div.ngo-window-body${o.flush ? '.flush' : ''}${o.dialog ? '.dialog' : ''}`);
  if (o.body) bodyEl.append(o.body);
  const el = h(`div.ngo-window.hb-win${o.cls ? '.' + o.cls : ''}${o.fit ? '.fit' : ''}`, { dataset: { win: o.id } }, bar, bodyEl);
  // fit: the window takes its content's size (up to maxW × maxH; only beyond that does the body scroll)
  const maxW = Math.min(o.maxW || o.w || 560, window.innerWidth - 24), maxH = Math.min(o.maxH || o.h || 480, window.innerHeight - 48);
  if (o.fit) { el.style.maxWidth = maxW + 'px'; el.style.maxHeight = maxH + 'px'; if (o.minW) el.style.minWidth = Math.min(o.minW, maxW) + 'px'; }
  else { el.style.width = maxW + 'px'; el.style.height = maxH + 'px'; }
  host.append(el);
  const W = el.offsetWidth, H = el.offsetHeight;
  // placement: near the origin when given, avoiding the composer (bottom-left) where possible
  let x, y;
  if (o.at === 'work') ({ x, y } = workZone(W));
  else if (o.at === 'below-right' && o.origin) { const r = o.origin.getBoundingClientRect(); x = r.right - W; y = r.bottom + 4; }
  else if (o.at === 'below' && o.origin) ({ x, y } = belowOrigin(o.origin, W, H, el));
  else if (o.at && typeof o.at === 'object') ({ x, y } = o.at);
  else if (o.origin && o.at !== 'center') {
    const r = o.origin.getBoundingClientRect();
    x = r.right + 14; y = r.top - 20;
    if (x + W > window.innerWidth - 8) x = r.left - W - 14;
    if (x < 8) x = clamp(r.left, 8, window.innerWidth - W - 8);
  } else { x = (window.innerWidth - W) / 2; y = (window.innerHeight - H) / 2; }
  // cascade so stacked windows never sit exactly on top of each other
  for (const other of wins) { if (Math.abs(other.x - x) < 8 && Math.abs(other.y - y) < 8) { x += 28; y += 28; } }
  const H2 = el.offsetHeight; // placement may have capped the height
  x = clamp(x, 6, window.innerWidth - W - 6); y = clamp(y, 40, window.innerHeight - H2 - 6);
  el.style.left = x + 'px'; el.style.top = y + 'px';
  const disposers = [];
  const dispose = () => { for (const fn of disposers.splice(0)) { try { fn(); } catch (e) { console.warn('[window] dispose', e); } } };
  const own = (fn) => { if (typeof fn === 'function') disposers.push(fn); return fn; };
  w = { id: o.id, el, bodyEl, titleEl, x, y, close, own, dispose, setTitle: (t) => { titleEl.textContent = t; }, ...o.meta };
  let closed = false;
  function close() {
    if (closed) return;
    closed = true;
    const i = wins.indexOf(w);
    if (i >= 0) wins.splice(i, 1);
    el.remove();
    hideTip();
    if (wins.length) activate(wins[wins.length - 1]);
    dispose();
    notifyWinChange();
    o.onClose?.();
  }
  closeBtn.onclick = (e) => { e.stopPropagation(); close(); };
  el.addEventListener('pointerdown', () => activate(w), true);
  // drag by the title bar
  bar.addEventListener('pointerdown', (e) => {
    if (e.target.closest('.ngo-winbtn')) return;
    const sx = e.clientX, sy = e.clientY, ox = w.x, oy = w.y;
    bar.setPointerCapture(e.pointerId);
    const mv = (ev) => {
      w.x = clamp(ox + ev.clientX - sx, -W + 80, window.innerWidth - 80);
      w.y = clamp(oy + ev.clientY - sy, 34, window.innerHeight - 40);
      el.style.left = w.x + 'px'; el.style.top = w.y + 'px';
    };
    const up = () => { bar.removeEventListener('pointermove', mv); bar.removeEventListener('pointerup', up); };
    bar.addEventListener('pointermove', mv); bar.addEventListener('pointerup', up);
  });
  // resize by the bottom-right corner (2026-11-30: a seat window opened low on the screen left its tabs no room and
  // could not be made bigger); once resized the window keeps that size and its body scrolls inside it
  const grip = h('div.hb-win-grip', { 'aria-hidden': 'true' });
  el.append(grip);
  grip.addEventListener('pointerdown', (e) => {
    e.preventDefault();
    e.stopPropagation();
    const r = el.getBoundingClientRect(), sx = e.clientX, sy = e.clientY;
    el.classList.add('resized');
    // on the whole page, not by pointer capture on the 12px grip: capture did not deliver the moves (2026-11-30)
    const mv = (ev) => {
      el.style.maxWidth = 'none';
      el.style.maxHeight = 'none';
      el.style.minWidth = '0';
      el.style.width = clamp(r.width + ev.clientX - sx, 280, window.innerWidth - r.left - 4) + 'px';
      el.style.height = clamp(r.height + ev.clientY - sy, 180, window.innerHeight - r.top - 4) + 'px';
    };
    const up = () => { window.removeEventListener('pointermove', mv, true); window.removeEventListener('pointerup', up, true); };
    window.addEventListener('pointermove', mv, true);
    window.addEventListener('pointerup', up, true);
  });
  activate(w);
  pop(el, o.origin);
  // a fit window that grows later (another tab, more rows) is nudged back inside the screen
  if (o.fit) new ResizeObserver(() => {
    const r = el.getBoundingClientRect();
    if (r.bottom > window.innerHeight - 6) { w.y = Math.max(40, window.innerHeight - 6 - r.height); el.style.top = w.y + 'px'; }
    if (r.right > window.innerWidth - 6) { w.x = Math.max(6, window.innerWidth - 6 - r.width); el.style.left = w.x + 'px'; }
  }).observe(el);
  notifyWinChange();
  return w;
}
/** Open under the clicked thing (a topology node), left-aligned with it, so the node and everything above it — its
 *  upstream — stay in view. With too little room below, open beside the topology column instead. */
function belowOrigin(origin, W, H, el) {
  const r = origin.getBoundingClientRect();
  const room = window.innerHeight - r.bottom - 14;
  if (room >= H) { // only when the whole window fits below: a capped one squeezed its tabs to a sliver
    // capped to the room below, so a taller tab later scrolls inside instead of climbing over the node
    el.style.maxHeight = room + 'px';
    return { x: r.left - 4, y: r.bottom + 8 };
  }
  const topo = document.getElementById('topo')?.getBoundingClientRect();
  const x = topo ? topo.right + 6 : r.right + 14;
  return { x, y: clamp(r.top - 30, 40, window.innerHeight - H - 6) };
}
/** Where windows go by default: over the topology (+ the artefact rail, then the stage), never over the chat column
 *  (its newest message and the composer must stay visible). Wide windows grow to the right, over the stage. */
export function workZone(W) {
  const topo = document.getElementById('topo')?.getBoundingClientRect();
  const x = topo ? topo.left + 8 : 24;
  return { x: Math.min(x, window.innerWidth - W - 8), y: 44 };
}
export function workWidth(extra = 0) {
  const topo = document.getElementById('topo')?.getBoundingClientRect();
  const frame = document.querySelector('.stage-view')?.getBoundingClientRect();
  if (!topo) return 560;
  const w = (frame ? frame.left : topo.right) - topo.left - 16 + extra;
  return Math.max(420, Math.round(w));
}
function pop(el, origin) {
  if (origin) {
    const r = origin.getBoundingClientRect(), e = el.getBoundingClientRect();
    el.style.transformOrigin = `${clamp(r.left + r.width / 2 - e.left, 0, e.width)}px ${clamp(r.top + r.height / 2 - e.top, 0, e.height)}px`;
  } else el.style.transformOrigin = 'center';
  el.classList.remove('ngo-open'); void el.offsetWidth; el.classList.add('ngo-open');
}
export function closeAll() { for (const w of wins.slice().reverse()) w.close(); }

/** Keep an anchored popup's pointer dismissal and trigger click in sync. */
export function anchoredPopup() {
  let current = null;
  const justClosed = new WeakMap();
  return {
    toggleClose(anchor) {
      const suppressed = justClosed.delete(anchor);
      const same = current?.anchor === anchor;
      current?.close();
      return suppressed || same;
    },
    track(anchor, el) {
      const close = () => {
        el.remove();
        document.removeEventListener('pointerdown', off, true);
        document.removeEventListener('keydown', onKey, true);
        if (current?.el === el) current = null;
      };
      const off = (e) => {
        if (el.contains(e.target)) return;
        if (anchor.contains(e.target)) {
          const gesture = new AbortController();
          justClosed.set(anchor, gesture);
          const clear = () => {
            if (justClosed.get(anchor) === gesture) justClosed.delete(anchor);
            gesture.abort();
          };
          const release = () => setTimeout(clear, 350);
          const opts = { capture: true, once: true, signal: gesture.signal };
          document.addEventListener('pointerdown', clear, opts);
          document.addEventListener('pointercancel', clear, opts);
          document.addEventListener('pointerup', release, opts);
        }
        close();
      };
      const onKey = (e) => {
        if (e.key !== 'Escape' || e.isComposing) return;
        e.preventDefault();
        e.stopPropagation();
        close();
      };
      document.addEventListener('pointerdown', off, true);
      document.addEventListener('keydown', onKey, true);
      current = { anchor, el, close };
      return close;
    },
  };
}
const menuPopup = anchoredPopup();

/** Small pop-up menu anchored to a button: items [{node or label, on, act}] */
export function menu(anchor, items) {
  if (menuPopup.toggleClose(anchor) || !items.length) return;
  const m = h('div.hb-menu.ngo-box.ngo-pop', items.map((it) => h(`button.menu-item${it.on ? '.on' : ''}`, { onclick: () => { close(); it.act(); } }, it.node ?? it.label ?? '')));
  document.body.append(m);
  const r = anchor.getBoundingClientRect();
  const mw = m.offsetWidth, mh = m.offsetHeight;
  m.style.left = clamp(r.right - mw, 6, window.innerWidth - mw - 6) + 'px';
  m.style.top = (r.bottom + mh + 6 > window.innerHeight ? r.top - mh - 6 : r.bottom + 6) + 'px';
  const close = menuPopup.track(anchor, m);
}

export function inlineNickname(name, save, onDone) {
  if (!save) return [name];
  const edit = (e) => {
    e.stopPropagation();
    if (!name.isConnected || btn.disabled) return;
    const value = name.textContent;
    const input = h('input.nick-in', { type: 'text', spellcheck: false, value, 'aria-label': '昵称' });
    const finish = async (commit) => {
      if (!input.isConnected) return;
      input.onblur = null;
      input.replaceWith(name);
      const next = input.value.trim();
      if (commit && next && next !== value) {
        btn.disabled = true;
        try { await save(next); } finally { btn.disabled = false; }
      }
      onDone?.();
    };
    input.onclick = (ev) => ev.stopPropagation();
    input.ondblclick = (ev) => ev.stopPropagation();
    input.onblur = () => finish(true);
    input.onkeydown = (ev) => {
      if (ev.isComposing || (ev.key !== 'Enter' && ev.key !== 'Escape')) return;
      ev.preventDefault();
      ev.stopPropagation();
      finish(ev.key === 'Enter');
    };
    name.replaceWith(input);
    input.focus();
    input.select();
  };
  const btn = h('button.nick-btn', { type: 'button', 'aria-label': '昵称', onclick: edit }, icon('edit', 16));
  name.ondblclick = edit;
  return [name, btn];
}

export function seatNickname(name, store, seat, onDone, onSave) {
  return inlineNickname(name, store.archived ? null : async (label) => {
    try {
      await store.api.patchSeat(seat.id, { label, custom_label: true });
      name.textContent = label;
      onSave?.(label);
      await store.refreshState();
    } catch (e) { toast(e.message, 'bad'); }
  }, onDone);
}
