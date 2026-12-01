// Ice-blue notice (tuuti). Only for real errors and outcomes the picture can't show by itself.
import { h, icon } from './util.js';

let box = null;
export function toast(text, kind = '', ms = 4200) {
  if (!box) { box = h('div.toasts'); document.body.append(box); }
  const msg = String(text);
  const t = h(`div.ngo-toast.ngo-pop.toast${kind ? '.' + kind : ''}`,
    kind === 'bad' || kind === 'warn' ? icon('warning', 16) : icon(kind === 'ok' ? 'check' : 'bell', 16),
    h('span.toast-msg', msg));
  let timer = null;
  const close = () => { clearTimeout(timer); t.remove(); };
  if (kind === 'bad' || kind === 'warn') {
    const copy = h('button.toast-act', { type: 'button', onclick: () => {
      navigator.clipboard?.writeText?.(msg).catch(() => {});
      copy.textContent = '已复制';
      setTimeout(() => { if (copy.isConnected) copy.textContent = '复制'; }, 1200);
    } }, '复制');
    const x = h('button.toast-act.toast-x', { type: 'button', onclick: close, 'aria-label': '关闭' }, '×');
    t.append(copy, x);
    t.addEventListener('pointerenter', () => clearTimeout(timer));
    t.addEventListener('pointerleave', () => { timer = setTimeout(close, Math.max(2500, ms)); });
  }
  box.append(t);
  timer = setTimeout(close, kind === 'bad' ? Math.max(ms, 7000) : ms);
  if (kind === 'bad') console.warn('[toast]', msg);
  return t;
}
