// 现状, three of the coordination column's folding sections (fold.js), all drawn from one answer of the kernel
// (/api/sessions/<sid>/standing): 等你 (what waits for the person's word: a seat's question, a proposed pin, a seat they
// stopped), 工单 (every work order that is not finished, one ticket each; a ticket opens in place to its second level)
// and 闹钟 · 额度. The fourth section, 席位, is the seat tree (topo.js). Nothing here calls a model, and nothing is
// explained in words that a picture can carry.
import { h, fill, seatColor, icon, HUMAN } from './util.js';
import { avatar, cells, kv } from './seatviz.js';
import { inline } from './md.js';
import { tip } from './tip.js';
import { toast } from './toast.js';
import { fold } from './fold.js';
import { opsFor, opKey } from './words.js';
import { orderRow, orderDetail, orderKeys, backLine, stateCells, FINAL } from './orders.js';

const firstLine = (text) => String(text || '').split('\n').map((x) => x.trim()).find(Boolean) || '';
const clock = (iso) => String(iso || '').slice(11, 16);

export function initStanding(store, ui) {
  const wait = fold('wait', { title: '等你', open: true });
  const work = fold('work', { title: '工单', open: true });
  const other = fold('other', { title: '闹钟 · 额度', open: false });
  const opened = new Set(); // tickets opened to their second level, by order name
  const backs = new Map(); // order name -> the send-back being written
  let painted = '';
  const label = (id) => (id === HUMAN ? '你' : store.label(id));
  const repaint = () => { painted = ''; paint(); };

  /** A seat's question to the person: it is answered in the conversation, so a click goes there. */
  function ask(item) {
    const el = h('button.sd-ask', { type: 'button' }, h('span.bang.sm', '!'),
      item.from ? avatar(item.from, label(item.from), { size: 24 }) : null, h('span.sd-ask-text', inline(firstLine(item.text))));
    el.onclick = () => ui.flashEntry(item.seq);
    return el;
  }
  /** A pin a seat proposed: the person adopts it or not, here. */
  function pin(item) {
    const keys = opsFor(store, 'pin', 'proposed').map((op) => opKey(op, async (o, b) => {
      b.disabled = true;
      try { await store.api.mark({ re: item.seq, op: o.op }); await store.refreshState(); }
      catch (err) { toast(err.message, 'bad'); b.disabled = false; }
    }, { disabled: store.archived }));
    const el = h('div.sd-ask.sd-pin', h('span.mini-sticky.k'), item.from ? avatar(item.from, label(item.from), { size: 24 }) : null,
      h('span.sd-ask-text', inline(firstLine(item.text))), h('span.sd-keys', keys));
    tip(el.querySelector('.sd-ask-text'), () => h('div.tip-text', item.text), { delay: 600 });
    return el;
  }
  /** A seat the person stopped: it takes nothing new (and its orders wait) until they let it go on. */
  function held(seat, waiting) {
    const go = h('button.bk', { type: 'button', disabled: !!store.archived }, icon('play', 16), '继续');
    go.onclick = async () => {
      go.disabled = true;
      try { await store.api.carryOn(seat.id); await store.refreshState(); }
      catch (err) { toast(err.message, 'bad'); go.disabled = false; }
    };
    return h('div.sd-ask.sd-held', avatar(seat.id, label(seat.id), { size: 24, cls: 'still' }), h('span.sd-ask-text', label(seat.id)),
      waiting ? h('span.sd-held-n', icon('pause', 16), String(waiting)) : null, h('span.sd-keys', go));
  }
  /** A ticket, and under it its second level while it is opened. */
  function ticket(o) {
    const open = opened.has(o.name);
    const row = orderRow(store, o, { opened: open, onOpen: () => { if (open) opened.delete(o.name); else opened.add(o.name); repaint(); } });
    if (!open) return [row];
    const draft = backs.get(o.name);
    const back = draft == null ? null : backLine(store, o, draft, {
      onDraft: (value) => backs.set(o.name, value),
      onClose: () => { backs.delete(o.name); repaint(); },
      onBlur: () => setTimeout(repaint), // what arrived while it was being written is drawn now
    });
    const keys = orderKeys(store, o, { onBack: () => { backs.set(o.name, backs.get(o.name) || ''); repaint(); } });
    if (back && !draft) setTimeout(() => back.input.isConnected && back.input.focus());
    return [row, orderDetail(store, o, ui, { keys, back: back?.el })];
  }
  function alarm(a) {
    const el = h('div.sd-alarm-row', { style: { '--seat': seatColor(a.seat) } }, icon(a.when ? 'eye' : 'clock', 16),
      h('span.sd-alarm-at', clock(a.at)), avatar(a.seat, label(a.seat), { size: 18 }), h('span.sd-ask-text', inline(firstLine(a.text))));
    tip(el, () => kv([
      ['叫谁', label(a.seat)], [a.when ? '最晚' : '到点', clock(a.at)], ['做什么', firstLine(a.text)],
      a.when ? ['在等', a.when.command] : null,
      a.when?.looked_at ? ['上次看', `退出码 ${a.when.exit_code ?? '—'}`] : null,
    ], '闹钟'));
    return el;
  }
  function quota(q) {
    if (q.used == null) return null;
    const el = h('div.sd-quota', h('span.sd-vendor', q.vendor), cells(q.used));
    tip(el, () => kv([[q.vendor, `${Math.round(q.used * 100)}%`]], '额度'));
    return el;
  }

  function paint() {
    // never redraw under the person's typing: the field would lose its text in progress and its focus
    const active = document.activeElement;
    if (active?.matches?.('input') && [wait.el, work.el].some((el) => el.contains(active))) return;
    const S = store.standing;
    const stopped = store.seats.filter((seat) => seat.held);
    const sig = JSON.stringify(S ? [S.asks, S.to_decide, S.work, S.alarms, S.quota, store.identity, stopped.map((s) => s.id),
      [...opened], [...backs.keys()], store.archived] : null);
    if (sig === painted) return;
    painted = sig;
    for (const section of [wait, work, other]) section.show(!!S);
    if (!S) return;

    const asks = S.asks || [], pins = S.to_decide || [], list = S.work || [];
    const waitingOn = (seat) => list.filter((o) => o.cause === 'held' && o.assignee === seat.id).length;
    const items = [...asks.map(ask), ...pins.map(pin), ...stopped.map((seat) => held(seat, waitingOn(seat)))];
    wait.show(items.length > 0);
    wait.count(items.length || null);
    fill(wait.body, items);

    const live = list.filter((o) => !FINAL.has(o.state));
    for (const name of [...opened]) if (!list.some((o) => o.name === name)) opened.delete(name);
    work.count(live.length);
    work.glance(stateCells(live));
    fill(work.body, list.length ? list.flatMap(ticket) : h('div.fold-empty'));

    const alarms = S.alarms || [];
    const next = [...alarms].sort((a, b) => String(a.at).localeCompare(String(b.at)))[0];
    other.count(alarms.length || null);
    other.glance(next ? h('span.gl-alarm', icon(next.when ? 'eye' : 'clock', 16), clock(next.at)) : null);
    fill(other.body, alarms.map(alarm), h('div.sd-quotas', (S.quota || []).map(quota)));
  }
  for (const topic of ['state', 'quotas', 'session-switched']) store.on(topic, paint);
  paint();
  return { wait: wait.el, work: work.el, other: other.el, paint: repaint };
}
