// "What is going on right now", answered without asking anyone: one line for every turn in flight, whoever it
// answers to. Who is doing which piece of work, for how long (and how long that seat's turns usually take), what it
// did last; or whom it is waiting for. Everything comes from what the workbench already holds (live turns, the
// session's turns, the rail's task titles); nothing here calls a model. Clicking a line opens that seat.
import { h, fill, seatColor, tsMs, IN_FLIGHT } from './util.js';
import { inline } from './md.js';

const REPAINT_MS = 10000; // durations are shown to the minute: often enough that the minute never looks stuck
const WORDS = { queued: '排队中', starting: '启动中', settling: '收尾中' };

/** A length of time for the person: seconds under a minute, else minutes, else hours and minutes. */
function span(sec) {
  sec = Math.max(0, Math.round(sec));
  if (sec < 60) return `${sec} 秒`;
  if (sec < 3600) return `${Math.floor(sec / 60)} 分`;
  return `${Math.floor(sec / 3600)} 小时 ${Math.floor(sec / 60) % 60} 分`;
}
const firstLine = (text) => String(text || '').split('\n').map((x) => x.trim()).find(Boolean) || '';

export function initNowBar(host, store, ui) {
  let painted = '';

  /** How long this seat's finished turns usually took (their median), or null when it has finished none. */
  function usual(seat, except) {
    const took = (store.state?.turns || [])
      .filter((t) => t.seat === seat && t.id !== except && t.status === 'done' && tsMs(t.started) != null && tsMs(t.ended) != null)
      .map((t) => (tsMs(t.ended) - tsMs(t.started)) / 1000).sort((a, b) => a - b);
    return took.length ? took[Math.floor((took.length - 1) / 2)] : null;
  }
  /** What the turn is about: the rail's name for it, else the first line of what set it off. */
  function about(L, turn) {
    const task = (store.topology.tasks || []).find((k) => k.turn === L.id);
    if (task?.title) return task.title;
    const seq = L.trigger ?? turn?.trigger;
    const e = seq == null ? null : (store.entries || []).find((x) => x.seq === seq);
    return e ? firstLine(store.shown(e.text, e.from)) : '';
  }
  function row(L) {
    const turn = store.turnById(L.id);
    const since = tsMs(turn?.started);
    const elapsed = since == null ? null : (Date.now() - since) / 1000;
    let state, detail = '';
    if (L.status === 'waiting_workspace') {
      state = store.waitingPhrase(L.waiting_on || turn?.waiting_on);
      detail = elapsed == null ? '' : `已等 ${span(elapsed)}`;
    } else if (L.status === 'running') {
      const norm = usual(L.seat, L.id);
      state = [elapsed == null ? '进行中' : `已 ${span(elapsed)}`, norm == null ? null : `它通常 ${span(norm)}`].filter(Boolean).join(' · ');
      const last = L.tools[L.tools.length - 1];
      // a call's summary usually opens with the tool's own name: say it once
      detail = !last ? L.currentAction || '' : last.text && last.name && String(last.text).startsWith(last.name) ? last.text : [last.name, last.text].filter(Boolean).join(' ');
    } else state = WORDS[L.status] || L.status;
    return { id: L.id, seat: L.seat, who: store.label(L.seat), what: about(L, turn), state, detail: firstLine(detail) };
  }
  function paint() {
    const rows = [...store.live.values()].filter((L) => IN_FLIGHT.has(L.status)).map(row);
    const sig = JSON.stringify(rows); // exactly what is shown: nothing drawn can change without it changing
    if (sig === painted) return;
    painted = sig;
    host.hidden = !rows.length;
    fill(host, rows.map((r) => {
      const el = h('button.now-row', { type: 'button', dataset: { turn: r.id, seat: r.seat } },
        h('span.cd-dot', { style: { background: seatColor(r.seat) } }), h('span.now-who', r.who),
        r.what ? h('span.now-what', inline(r.what)) : null, h('span.now-state', r.state),
        r.detail ? h('span.now-detail', r.detail) : null);
      el.onclick = () => ui.openSeat?.(r.seat, el);
      return el;
    }));
  }
  for (const topic of ['live', 'state', 'topology', 'entry', 'session-switched']) store.on(topic, paint);
  setInterval(paint, REPAINT_MS);
  paint();
}
