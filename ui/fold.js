// A section of a column that folds: a title bar (a triangle, the title, how many, a small picture that stays in sight
// while it is folded) over its body. Made once; a repaint changes only its body, count and picture. Whether it is
// open is the person's choice and is kept per section (localStorage), across repaints and reloads.
import { h, fill } from './util.js';

const KEY = (name) => `hb:fold:${name}`;

function remembered(name, fallback) {
  try { const value = localStorage.getItem(KEY(name)); return value == null ? fallback : value === '1'; } catch { return fallback; }
}

export function fold(name, { title, open = true }) {
  const n = h('span.fold-n', { hidden: true });
  const glance = h('span.fold-glance');
  const head = h('button.fold-head', { type: 'button' }, h('span.fold-tri'), h('span.fold-title', title), n, h('span.grow'), glance);
  const body = h('div.fold-body');
  const el = h('section.fold', { dataset: { fold: name } }, head, body);
  const set = (shown) => {
    el.classList.toggle('open', shown);
    head.setAttribute('aria-expanded', String(shown));
    body.hidden = !shown;
  };
  set(remembered(name, open));
  head.onclick = () => {
    const shown = !el.classList.contains('open');
    try { localStorage.setItem(KEY(name), shown ? '1' : '0'); } catch {}
    set(shown);
    // what is drawn from this section's rects (the wires) follows
    el.dispatchEvent(new CustomEvent('hb:fold', { bubbles: true, detail: { name, open: shown } }));
  };
  return {
    el, body,
    count(value) { n.hidden = value == null; n.textContent = value == null ? '' : String(value); },
    glance(...kids) { fill(glance, ...kids); },
    show(visible) { el.hidden = !visible; },
  };
}
