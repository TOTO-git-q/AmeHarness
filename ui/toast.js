// Ice-blue notice (tuuti). Only for real errors and outcomes the picture can't show by itself.
import { h, icon } from './util.js';

let box = null;
export function toast(text, kind = '', ms = 4200) {
  if (!box) { box = h('div.toasts'); document.body.append(box); }
  const t = h(`div.ngo-toast.ngo-pop.toast${kind ? '.' + kind : ''}`, kind === 'bad' || kind === 'warn' ? icon('warning', 16) : icon(kind === 'ok' ? 'check' : 'bell', 16), h('span', String(text)));
  box.append(t);
  setTimeout(() => t.remove(), ms);
  if (kind === 'bad') console.warn('[toast]', text);
  return t;
}
