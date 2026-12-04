// 现状: what the person would otherwise have to go and ask for, drawn from one answer of the kernel
// (/api/sessions/<sid>/standing): what waits for their word, every work order that is not closed and who holds it
// now, the alarms that are set, what the seats settled by themselves, how much of each vendor's quota is used.
// A work order reads left to right as "who has it, what it is, how its checks went, how often it came back";
// nothing here calls a model, and nothing is explained in words that a picture can carry.
import { h, fill, seatColor, icon, HUMAN } from './util.js';
import { avatar, cells, kv, typing } from './seatviz.js';
import { inline } from './md.js';
import { tip } from './tip.js';
import { toggleWindow } from './windows.js';

const CHECK_CELLS = 12; // a row's check strip never outgrows its line: past this each cell stands for several checks
const firstLine = (text) => String(text || '').split('\n').map((x) => x.trim()).find(Boolean) || '';
const clock = (iso) => String(iso || '').slice(11, 16);
const money = (usd) => (usd ? `$${Number(usd).toFixed(2)}` : null);

// A work order's state as a picture: who holds it now and the mark beside them. `who` reads the row.
const HOLDS = {
  working: { who: (row) => row.waiting_on, mark: () => typing(), busy: true },
  returned: { who: (row) => row.waiting_on, mark: () => icon('refresh', 16) },
  handed_back: { who: (row) => row.waiting_on, mark: () => icon('mail', 16) },
  stuck: { who: (row) => row.seat, mark: () => icon('warning', 16) },
  paused: { who: (row) => row.seat, mark: () => icon('pause', 16) },
  closed: { who: (row) => row.owner, mark: () => icon('check', 16) },
};

export function initStanding(host, store, ui) {
  let painted = '';
  const label = (id) => (id === HUMAN ? '你' : store.label(id));
  const face = (id, opts) => avatar(id, label(id), { size: 24, ...opts });

  /** The checks the board ran on the last hand-back, one cell each: passed filled, failed red. */
  function checks(row) {
    if (!row.checks) return null;
    const [passed, total] = row.checks;
    const per = Math.max(1, Math.ceil(total / CHECK_CELLS));
    const strip = [];
    for (let i = 0; i < total; i += per) strip.push(h(i + per <= passed ? 'i.done' : 'i.bad'));
    return h('span.ws-cells.sd-checks', strip);
  }
  function order(row) {
    const hold = HOLDS[row.state] || HOLDS.stuck;
    const who = hold.who(row);
    const el = h(`button.sd-order.sd-${row.state}${who === HUMAN ? '.sd-yours' : ''}`,
      { type: 'button', style: { '--seat': seatColor(row.seat || row.owner) } },
      who ? face(who, { running: !!hold.busy }) : null,
      h('span.sd-name', inline(row.name || firstLine(row.goal))),
      checks(row),
      row.returns ? h('span.ws-cells.sd-returns', Array.from({ length: Math.min(row.returns, 5) }, () => h('i'))) : null,
      h('span.grow'), hold.mark(),
      money(row.cost_usd) ? h('span.sd-cost', money(row.cost_usd)) : null);
    tip(el, () => kv([
      ['工单', row.name || '—'], ['要做成', firstLine(row.goal)], ['在谁手上', who ? label(who) : '—'],
      row.checks ? ['黑板检查', `${row.checks[0]} / ${row.checks[1]}`] : null,
      row.returns ? ['退回', `${row.returns} 次`] : null, ['回合', row.turns],
      row.reason ? ['卡在', row.reason] : null, ['开单', String(row.since || '').slice(0, 16).replace('T', ' ')],
    ]));
    el.onclick = () => row.seat && ui.openSeat?.(row.seat, el);
    return el;
  }
  /** Something held for the person's word: a seat's question, a proposed pin, an approval. */
  function pending(item) {
    const el = h('button.sd-ask', { type: 'button' }, h('span.bang.sm', '!'),
      item.from ? face(item.from) : null, h('span.sd-ask-text', inline(firstLine(item.text))));
    el.onclick = () => (item.seq != null ? ui.flashEntry(item.seq)
      : toggleWindow('approvals', () => ui.openWindow('approvals', el)));
    return el;
  }
  function alarm(a) {
    const el = h('span.sd-alarm', { style: { '--seat': seatColor(a.seat) } }, icon(a.when ? 'eye' : 'clock', 16), h('span', clock(a.at)));
    tip(el, () => kv([
      ['叫谁', label(a.seat)], [a.when ? '最晚' : '到点', clock(a.at)], ['做什么', firstLine(a.text)],
      a.when ? ['在等', a.when.command] : null,
      a.when?.looked_at ? ['上次看', `退出码 ${a.when.exit_code ?? '—'}`] : null,
    ], '闹钟'));
    return el;
  }
  function quota(q) {
    if (q.used == null) return null;
    const el = h('span.sd-quota', h('span.sd-vendor', q.vendor), cells(q.used));
    tip(el, () => kv([[q.vendor, `${Math.round(q.used * 100)}%`]], '额度'));
    return el;
  }
  function paint() {
    const S = store.standing;
    const sig = JSON.stringify(S ? [S.asks, S.to_decide, S.work, S.alarms, (S.decided_for_you || []).length, S.quota] : null);
    if (sig === painted) return;
    painted = sig;
    if (!S) { host.hidden = true; return; }
    const asks = [...(S.asks || []), ...(S.to_decide || [])].map(pending);
    const orders = (S.work || []).map(order);
    const decided = (S.decided_for_you || []).length;
    const settled = decided ? h('button.sd-decided', { type: 'button' }, icon('bookmark', 16), h('span', String(decided))) : null;
    if (settled) {
      settled.onclick = () => toggleWindow('pins', () => ui.openWindow('pins', settled));
      tip(settled, () => kv((S.decided_for_you || []).slice(-8).map((d) => [label(d.from), firstLine(d.text).slice(0, 60)]), '席位自己定了的'));
    }
    const foot = [...(S.alarms || []).map(alarm), settled, h('span.sd-quotas', (S.quota || []).map(quota))].filter(Boolean);
    host.hidden = false;
    fill(host, asks.length ? h('div.sd-asks', asks) : null, orders.length ? h('div.sd-orders', orders) : null, h('div.sd-foot', foot));
  }
  for (const topic of ['state', 'quotas', 'session-switched']) store.on(topic, paint);
  paint();
}
