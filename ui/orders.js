// A work order drawn as a ticket in the 工单 section of the coordination column (standing.js): who has it in hand now and
// the mark beside them, its name, its required checks as cells, how often it came back, what it cost. Opened (the second
// level), it shows under itself why it stands where it does, each check, what its seat handed back and the person's
// moves on it. What each state, reason, cause and check result is called comes from the kit (state.words.order).
import { h, seatColor, icon, HUMAN } from './util.js';
import { avatar, kv, typing } from './seatviz.js';
import { inline, renderMarkdown } from './md.js';
import { tip } from './tip.js';
import { toast } from './toast.js';
import { handBackView } from './handback.js';

const CHECK_CELLS = 12; // a strip never outgrows its line: past this many checks each cell stands for several
const RETURN_CELLS = 5;
// In review these reasons are good news (the work is done); any other one asks the owner to look.
const FINE = new Set(['done', 'checks_passed']);
// Reasons that only say how an order first came into the queue: no word next to the cause for them.
const PLAIN = new Set(['dispatched', 'added']);
export const FINAL = new Set(['merged', 'dropped']);
const firstLine = (text) => String(text || '').split('\n').map((x) => x.trim()).find(Boolean) || '';
const money = (usd) => (usd ? `$${Number(usd).toFixed(2)}` : null);

/** Who has the order in hand now (a seat or the person) and the mark drawn beside them. */
const HOLDS = {
  queued: { who: (o) => (o.cause === 'held' ? HUMAN : o.assignee || o.like_seat), mark: (o) => icon(o.cause === 'held' ? 'pause' : 'hourglass', 16) },
  working: { who: (o) => o.assignee, mark: () => typing(), busy: true },
  checking: { who: (o) => o.assignee, mark: () => icon('fcheck', 16) },
  review: { who: (o) => o.owner_seat, mark: (o) => icon(FINE.has(o.reason) ? 'mail' : 'warning', 16) },
  closing: { who: (o) => o.owner_seat, mark: () => icon('refresh', 16) },
  merged: { who: (o) => o.owner_seat, mark: () => icon('check', 16) },
  dropped: { who: (o) => o.owner_seat, mark: () => icon('binfull', 16) },
};
const holdOf = (o) => HOLDS[o.state] || HOLDS.queued;

export const orderWords = (store) => store.state?.words?.order || {};

/** Why the order stands where it does, in the kit's words: while it waits in the queue, what keeps it there (and what
 *  sent it back, when something did); otherwise the reason of its last move. */
export function orderWhy(store, o) {
  const W = orderWords(store);
  const reason = W.reasons?.[o.reason] || o.reason || '';
  if (o.state !== 'queued') return reason;
  const cause = W.causes?.[o.cause || 'starting'] || o.cause || '';
  return [PLAIN.has(o.reason) ? null : reason, cause].filter(Boolean).join(' · ');
}

/** The order waits for the person: it is theirs to look at, or its seat waits for them to let it go on. */
export const orderIsYours = (o) => holdOf(o).who(o) === HUMAN;
/** A handed-back order that did not end well: its owner should look before anything else happens to it. */
export const orderNeedsLook = (o) => o.state === 'review' && !FINE.has(o.reason);

function checkCells(o) {
  const results = Object.values(o.verdicts || {});
  if (!results.length) return null;
  const pending = o.state === 'checking' || o.state === 'closing';
  const per = Math.max(1, Math.ceil(results.length / CHECK_CELLS));
  const strip = [];
  for (let i = 0; i < results.length; i += per) {
    const group = results.slice(i, i + per);
    const look = group.includes('failed') ? '.bad' : group.includes('undecided') ? '.unk'
      : group.includes('missing') ? (pending ? '.run' : '') : '.done';
    strip.push(h(`i${look}`));
  }
  return h('span.ws-cells.sd-checks', strip);
}

/** The ticket, one line. `onOpen`: what a click does (opens its second level). */
export function orderRow(store, o, { onOpen = null, opened = false } = {}) {
  const W = orderWords(store);
  const hold = holdOf(o);
  const who = hold.who(o);
  const label = (id) => (id === HUMAN ? '你' : store.label(id));
  const el = h(`div.sd-order.sd-${o.state}${who === HUMAN ? '.sd-yours' : ''}${orderNeedsLook(o) ? '.sd-look' : ''}${opened ? '.opened' : ''}`,
    { tabindex: 0, role: 'button', 'aria-expanded': String(opened), dataset: { order: o.name }, style: { '--seat': seatColor(o.assignee || o.like_seat || o.owner_seat) } },
    who ? avatar(who, label(who), { size: 24, running: !!hold.busy }) : null,
    h('span.sd-name', inline(o.name || firstLine(o.goal))),
    checkCells(o),
    o.returns_used ? h('span.ws-cells.sd-returns', Array.from({ length: Math.min(o.returns_used, RETURN_CELLS) }, () => h('i'))) : null,
    h('span.grow'), hold.mark(o),
    money(o.cost_usd) ? h('span.sd-cost', money(o.cost_usd)) : null);
  tip(el, () => kv([
    ['工单', o.name], ['要做成', firstLine(o.goal)],
    [W.states?.[o.state] || o.state, orderWhy(store, o) || '—'],
    ['在谁手上', who ? label(who) : '—'],
    o.returns_used ? ['退回', `${o.returns_used} 次`] : null,
    ['回合', o.turns ?? 0], money(o.cost_usd) ? ['花费', money(o.cost_usd)] : null,
  ]), { delay: 700 });
  if (onOpen) {
    el.onclick = () => onOpen(o, el);
    el.onkeydown = (ev) => { if (ev.key === 'Enter' && ev.target === el) onOpen(o, el); };
  }
  return el;
}

/** One cell per order, coloured by where it stands: the 工单 title bar keeps it in sight while the section is folded. */
export function stateCells(list) {
  return h('span.gl-cells', list.map((o) => h(`i.gl-${o.state}${orderIsYours(o) ? '.gl-yours' : ''}${orderNeedsLook(o) ? '.gl-look' : ''}`)));
}

/* ---------------------------------------------------------------- the second level: what an opened ticket shows */

const run = async (store, promise, button) => {
  if (button) button.disabled = true;
  try { await promise; await store.refreshState(); }
  catch (e) { toast(e.message, 'bad'); if (button?.isConnected) button.disabled = false; }
};
const key = (store, label, img, fn) => h('button.bk', { type: 'button', disabled: !!store.archived, onclick: (ev) => { ev.stopPropagation(); fn(ev.currentTarget); } },
  img ? icon(img, 16) : null, label);
/** A key that asks once more before it acts (作废 cannot be undone). */
function armedKey(store, label, fn) {
  let armed = null;
  const b = key(store, label, null, (button) => {
    if (!armed) {
      b.classList.add('armed'); b.lastChild.textContent = '确定？';
      armed = setTimeout(() => { armed = null; b.classList.remove('armed'); b.lastChild.textContent = label; }, 3500);
      return;
    }
    clearTimeout(armed); armed = null; fn(button);
  });
  return b;
}

/** The person's moves on an order, as far as its state allows them. `onBack`: open the line that asks what to change. */
export function orderKeys(store, o, { onBack }) {
  if (FINAL.has(o.state) || o.state === 'closing') return [];
  const keys = [];
  if (o.state === 'review') {
    keys.push(key(store, '合并', 'check', (b) => run(store, store.api.orderAction(o.name, 'close'), b)));
    keys.push(key(store, '退回', 'refresh', () => onBack(o)));
  }
  if (o.cause === 'held' && o.assignee) keys.push(key(store, '继续', 'play', (b) => run(store, store.api.carryOn(o.assignee), b)));
  keys.push(armedKey(store, '作废', (b) => run(store, store.api.orderAction(o.name, 'drop'), b)));
  return keys;
}

/** The line that sends an order back: what to change, then 退回 (or Enter); Escape lets it go. */
export function backLine(store, o, draft, { onDraft, onClose, onBlur }) {
  const input = h('input.veto-in', { spellcheck: false, value: draft || '', placeholder: '改什么' });
  const send = (button) => {
    const text = input.value.trim();
    if (!text) { input.focus(); return; }
    onClose();
    run(store, store.api.orderAction(o.name, 'send-back', { text }), button);
  };
  input.oninput = () => onDraft(input.value);
  input.onkeydown = (ev) => { if (ev.isComposing) return; if (ev.key === 'Enter') send(); if (ev.key === 'Escape') onClose(); };
  input.onblur = onBlur;
  return { el: h('div.sd-back', input, key(store, '退回', 'send', send)), input };
}

/** Under an opened ticket: why it stands there, the whole goal, each required check with its result, what its seat
 *  handed back, the person's moves. */
export function orderDetail(store, o, ui, { keys = [], back = null } = {}) {
  const W = orderWords(store);
  const checks = Object.entries(o.verdicts || {});
  const goal = String(o.goal || '').trim();
  return h('div.od', { style: { '--seat': seatColor(o.assignee || o.like_seat || o.owner_seat) } },
    h('div.od-why', h('b', W.states?.[o.state] || o.state), h('span', orderWhy(store, o))),
    goal && goal !== o.name ? h('div.od-goal', renderMarkdown(goal)) : null,
    checks.length ? h('ul.od-checks', checks.map(([command, result]) =>
      h(`li.od-${result}`, h('i'), h('code', command), h('span.od-word', W.checks?.[result] || result)))) : null,
    o.hand_back?.status ? handBackView(o.hand_back, store, ui, { label: `交回 › ${o.name}` }) : null,
    keys.length ? h('div.od-keys', keys) : null,
    back);
}
