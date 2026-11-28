// Hover bubble (the NGO tooltip balloon). The only place in the first-level view where exact numbers and parameter
// names may appear. tip(el, () => Node|string|null).
import { h } from './util.js';

let bubble = null, owner = null, timer = null;
function ensure() {
  if (!bubble) { bubble = h('div#tip.ngo-tooltip.hb-tip', { hidden: true }); document.body.append(bubble); }
  return bubble;
}
export function hideTip() { clearTimeout(timer); if (bubble) bubble.hidden = true; owner = null; }
export function showTipAt(el, content) {
  const b = ensure();
  if (content == null || content === '') { hideTip(); return; }
  b.replaceChildren(content instanceof Node ? content : h('div.tip-text', String(content)));
  b.hidden = false;
  b.classList.remove('ngo-pop'); void b.offsetWidth; b.classList.add('ngo-pop');
  const r = el.getBoundingClientRect();
  const bw = b.offsetWidth, bh = b.offsetHeight;
  let x = r.left + r.width / 2 - bw + 28, y = r.top - bh - 12;
  let below = false;
  if (y < 40) { y = r.bottom + 12; below = true; }
  x = Math.max(6, Math.min(window.innerWidth - bw - 6, x));
  b.classList.toggle('below', below);
  b.style.left = x + 'px'; b.style.top = y + 'px';
}
export function tip(el, fn, { delay = 260 } = {}) {
  el.addEventListener('mouseenter', () => {
    owner = el; clearTimeout(timer);
    timer = setTimeout(() => { if (owner === el && el.isConnected) showTipAt(el, fn()); }, delay);
  });
  el.addEventListener('mouseleave', () => { if (owner === el) hideTip(); });
  el.addEventListener('mousedown', () => hideTip());
  return el;
}
