// What entry states are called and which marks are offered as buttons. Both come from the kernel: state.words is
// the kit's `words` policy (defaults.json, overridable per session), state.transitions is what may happen to an
// entry from which state. Nothing here knows a kind, a state or an op by name.
import { h, icon } from './util.js';
import { tip } from './tip.js';

export const wordsOf = (store, kind) => store.state?.words?.[kind] || {};

/** The word for an entry's state (the raw state when the policy names none). */
export function stateWord(store, kind, state) {
  return wordsOf(store, kind).states?.[state] ?? state ?? '';
}

/** The word every entry of a kind carries until something happens to it (that of its first listed state): rows that
 *  still carry it need no tag. */
export function plainWord(store, kind) {
  const states = wordsOf(store, kind).states || {};
  const first = Object.keys(states)[0];
  return first ? states[first] : null;
}

/** [[word, [states…]]] in the policy's order: states that share a word are one group to the person. */
export function stateGroups(store, kind) {
  const groups = new Map();
  for (const [state, word] of Object.entries(wordsOf(store, kind).states || {})) {
    if (!groups.has(word)) groups.set(word, []);
    groups.get(word).push(state);
  }
  return [...groups];
}

/** The buttons for an entry in `state`: the policy's ops that the kernel allows from that state, in policy order. */
export function opsFor(store, kind, state) {
  const allowed = store.state?.transitions?.[kind] || {};
  return Object.entries(wordsOf(store, kind).ops || {})
    .map(([op, c]) => [op, typeof c === 'string' ? { label: c } : c])
    .filter(([op, c]) => c && c.label && (allowed[op]?.from || []).includes(state) && (!c.on || c.on.includes(state)))
    .map(([op, c]) => ({ op, ...c }));
}

const ICONS = { pin: () => h('span.mini-sticky.k'), veto: () => h('span.x'), check: () => icon('check', 16) };

/** One small key for an op (the `bk` look the board uses), with its tip; `onPress(op)` does the work. */
export function opKey(o, onPress, { disabled = false } = {}) {
  const b = h(`button.bk.bk-${o.icon || 'plain'}`, { type: 'button', disabled, dataset: { op: o.op } }, ICONS[o.icon]?.() || null, o.label);
  if (o.tip) tip(b, () => h('div.tip-text', o.tip));
  b.onclick = (ev) => { ev.stopPropagation(); onPress(o, b); };
  return b;
}
