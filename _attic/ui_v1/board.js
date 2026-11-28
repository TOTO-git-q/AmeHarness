// Middle column · the blackboard: Pins, open Asks, propose buttons, the Worklog ledger, full entry stream.
// All of it is a filtered view of the log + the kernel's reduced states (§2); writes go through api.mark/post.
import { h, fill, swap, autoStick, seatStyle, guard, toast, fmtTime, rich, debounce } from './util.js';
import { entryView, who, toList, stateLabel } from './entry.js';

export function initBoard(root, store) {
  const api = store.api;
  const counts = h('span.col-counts.mono');
  const pinsEl = h('div.sec-body');
  const asksEl = h('div.sec-body');
  const propEl = h('div.sec-body');
  const wlEl = h('div.sec-body');
  const pinsHead = h('div.sec-head');
  const asksHead = h('div.sec-head');
  const propHead = h('div.sec-head');
  const wlHead = h('div.sec-head');
  const propSec = h('section.sec.sec-prop', propHead, propEl);
  const top = h('div.board-top.scroll',
    h('section.sec.sec-pins', pinsHead, pinsEl),
    h('section.sec.sec-asks', asksHead, asksEl),
    propSec,
    h('section.sec.sec-wl', wlHead, wlEl));
  const stream = h('div.stream.scroll');
  const hideMarks = h('input', { type: 'checkbox', checked: false });
  const filterSeat = h('select.mini-select', { title: '只看某个席位' });
  const streamHead = h('div.stream-head',
    h('span.sec-title', '条目流'), h('span.sec-tag', 'STREAM'), h('span.grow'),
    filterSeat, h('label.check.small', hideMarks, '隐藏标记'));
  root.append(h('div.col-head', h('span.col-title', '黑板'), h('span.col-tag', 'BOARD'), h('span.grow'), counts), top, streamHead, stream);

  const ui = { showResolvedAsks: false, showClosedWl: false, showRemovedPins: false, addingPin: false, vetoing: null };
  const secHead = (el, title, tag, n, extra) => fill(el, h('span.sec-title', title), h('span.sec-tag', tag), n != null ? h('span.sec-n.mono', n) : null, h('span.grow'), extra || null);
  const meta = (e, extra) => h('div.item-meta', who(e.from), extra || null, h('span.grow'), h('span.seq.mono', `#${e.seq}`), h('span.time.mono', fmtTime(e.ts)));

  /* ---------- Pins */
  function paintPins() {
    const active = store.pins.filter((p) => p.state === 'active');
    const proposed = store.pins.filter((p) => p.state === 'proposed');
    const removed = store.pins.filter((p) => p.state === 'removed');
    secHead(pinsHead, '共识', 'PINS', active.length + (proposed.length ? ` +${proposed.length}` : ''),
      h('button.ghost-btn', { onclick: () => { ui.addingPin = !ui.addingPin; paintPins(); } }, ui.addingPin ? '取消' : '＋ 手写'));
    const rows = [];
    for (const p of active) rows.push(h('div.pin', { style: seatStyle(p.from) },
      h('div.pin-text', { html: rich(p.text) }),
      h('div.item-meta', who(p.from), p.data && p.data.source != null ? h('button.re', { onclick: () => store.emit('jump', p.data.source) }, `源自 #${p.data.source}`) : null,
        h('span.grow'), h('button.mini.ghost', { title: '摘除这条共识', onclick: () => guard(api.mark({ re: p.seq, op: 'unpin' })) }, '摘除'), h('span.seq.mono', `#${p.seq}`))));
    for (const p of proposed) rows.push(h('div.pin.proposed', { style: seatStyle(p.from) },
      h('div.pin-text', { html: rich(p.text) }),
      h('div.item-meta', who(p.from), h('span.state.s-proposed', '提议中'), h('span.grow'),
        h('button.mini.accept', { onclick: () => guard(api.mark({ re: p.seq, op: 'accept' })) }, '接受'),
        h('button.mini.ghost', { onclick: () => guard(api.mark({ re: p.seq, op: 'unpin' })) }, '摘除'),
        h('span.seq.mono', `#${p.seq}`))));
    if (ui.addingPin) {
      const inp = h('textarea.pin-input', { rows: 2, placeholder: '写下一条共识，回车钉上（Shift+Enter 换行）' });
      const add = async () => {
        const t = inp.value.trim(); if (!t) return;
        const r = await guard(api.post({ kind: 'pin', text: t, to: ['*'] }));
        if (r !== undefined) { ui.addingPin = false; paintPins(); }
      };
      inp.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); add(); } if (e.key === 'Escape') { ui.addingPin = false; paintPins(); } });
      rows.push(h('div.pin.adding', inp, h('div.row-end', h('button.mini.accept', { onclick: add }, '钉上'))));
      setTimeout(() => inp.focus());
    }
    if (!rows.length) rows.push(h('div.empty.small', '还没有共识。Worklog 里的 📌 一键升格，或手写一条。'));
    if (removed.length) rows.push(h('button.fold', { onclick: () => { ui.showRemovedPins = !ui.showRemovedPins; paintPins(); } }, `${ui.showRemovedPins ? '▾' : '▸'} 已摘除 ${removed.length}`));
    if (ui.showRemovedPins) for (const p of removed) rows.push(h('div.pin.removed', h('div.pin-text', p.text), meta(p)));
    swap(pinsEl, rows);
  }

  /* ---------- Asks */
  function askCard(a) {
    const inp = h('textarea.ask-input', { rows: 1, placeholder: `回复 ${a.from}…（Ctrl+Enter）` });
    const cont = h('input', { type: 'checkbox', checked: store.seat(a.from) != null });
    const reply = async () => {
      const t = inp.value.trim(); if (!t) { inp.focus(); return; }
      const r = await guard(api.post({ kind: 'msg', text: t, to: [a.from], re: a.seq }));
      if (r === undefined) return;
      if (cont.checked && store.seat(a.from)) await guard(api.run(a.from, {}), `${a.from} 继续`);
    };
    inp.addEventListener('keydown', (e) => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); reply(); } });
    inp.addEventListener('input', () => { inp.style.height = 'auto'; inp.style.height = Math.min(120, inp.scrollHeight) + 'px'; });
    return h('div.ask', { style: seatStyle(a.from), dataset: { seq: a.seq } },
      h('div.item-meta', who(a.from), toList(a.to), h('span.grow'),
        h('button.link.small', { title: '不回复，直接 mark resolve', onclick: () => guard(api.mark({ re: a.seq, op: 'resolve' })) }, '标记已解决'),
        h('span.seq.mono', `#${a.seq}`), h('span.time.mono', fmtTime(a.ts))),
      h('div.ask-text', { html: rich(a.text) }),
      h('div.ask-reply', inp,
        store.seat(a.from) ? h('label.check.small', { title: `回复后立即让 ${a.from} 跑一回合` }, cont, '并让它继续') : null,
        h('button.mini.primary', { onclick: reply }, '回复')));
  }
  function paintAsks() {
    const open = store.asks.filter((a) => a.state !== 'resolved');
    const done = store.asks.filter((a) => a.state === 'resolved');
    secHead(asksHead, '待拍板', 'ASKS', open.length || '0');
    asksHead.classList.toggle('hot', open.length > 0);
    const rows = open.map(askCard);
    if (!open.length) rows.push(h('div.empty.small', '没有等你拍板的事。'));
    if (done.length) rows.push(h('button.fold', { onclick: () => { ui.showResolvedAsks = !ui.showResolvedAsks; paintAsks(); } }, `${ui.showResolvedAsks ? '▾' : '▸'} 已解决 ${done.length}`));
    if (ui.showResolvedAsks) for (const a of done) rows.push(h('div.ask.resolved', { style: seatStyle(a.from) }, h('div.ask-text', a.text), meta(a)));
    // keep typed replies across repaints
    const drafts = new Map([...asksEl.querySelectorAll('.ask')].map((el) => [el.dataset.seq, el.querySelector('textarea')?.value]));
    swap(asksEl, rows);
    for (const el of asksEl.querySelectorAll('.ask')) { const d = drafts.get(el.dataset.seq); if (d) el.querySelector('textarea').value = d; }
  }

  /* ---------- Proposals */
  function paintProps() {
    const open = store.proposals.filter((p) => !p.state || p.state === 'open');
    propSec.hidden = !open.length;
    secHead(propHead, '一键建议', 'PROPOSE', open.length);
    swap(propEl, open.map((p) => {
      const pr = p.data && p.data.propose || {};
      const act = pr.action || {};
      const go = h('button.prop-go', { title: `${act.method || 'POST'} ${act.path || ''}\n${act.body ? JSON.stringify(act.body, null, 1) : ''}` }, h('span.prop-arrow', '▶'), pr.label || '执行');
      go.addEventListener('click', async () => {
        go.disabled = true;
        try {
          if (!act.path) throw new Error('该建议没有 action.path');
          await api.action(act);
          await api.mark({ re: p.seq, op: 'done' });
          toast(`已执行：${pr.label || act.path}`, 'ok', 2600);
        } catch (e) { toast(`执行建议失败：${e.message}`); go.disabled = false; }
      });
      const body = act.body && (act.body.text || act.body.prompt);
      return h('div.prop', { style: seatStyle(p.from) },
        h('div.item-meta', who(p.from), h('span.muted', '建议'), h('span.grow'), h('span.seq.mono', `#${p.seq}`)),
        h('div.prop-row', go, h('span.prop-path.mono', `${(act.method || 'POST').toUpperCase()} ${act.path || '?'}`), h('span.grow'),
          h('button.mini.ghost', { onclick: () => guard(api.mark({ re: p.seq, op: 'dismiss' })) }, '忽略')),
        body ? h('div.prop-body', String(body)) : null);
    }));
  }

  /* ---------- Worklog */
  function wlItem(w) {
    const closed = w.state === 'pinned' || w.state === 'vetoed';
    const src = w.data && w.data.turn ? h('span.src.mono', { title: '来源回合' }, w.data.turn) : w.re != null ? h('button.re', { onclick: () => store.emit('jump', w.re) }, `↩${w.re}`) : null;
    const actions = closed ? h('span.state', { class: `s-${w.state}` }, stateLabel(w.state)) : h('span.wl-acts',
      h('button.wl-btn.pin', { title: '钉成共识（mark pin）', onclick: () => guard(api.mark({ re: w.seq, op: 'pin' })) }, '📌'),
      h('button.wl-btn.veto', { title: '否决（mark veto）', class: ui.vetoing === w.seq ? 'on' : '', onclick: () => { ui.vetoing = ui.vetoing === w.seq ? null : w.seq; paintWl(); } }, '✕'));
    let vetoForm = null;
    if (ui.vetoing === w.seq && !closed) {
      const reason = h('input', { placeholder: '一句理由（可空）' });
      const redo = h('input', { type: 'checkbox', checked: true });
      const go = async () => {
        const r = await guard(api.mark({ re: w.seq, op: 'veto', text: reason.value.trim() || undefined, run: redo.checked }));
        if (r !== undefined) { ui.vetoing = null; paintWl(); }
      };
      reason.addEventListener('keydown', (e) => { if (e.key === 'Enter') go(); if (e.key === 'Escape') { ui.vetoing = null; paintWl(); } });
      vetoForm = h('div.veto-form', reason, h('label.check.small', redo, `让 ${w.from} 重做`), h('button.mini.danger', { onclick: go }, '否决'));
      setTimeout(() => reason.focus());
    }
    return h('div.wl', { class: `${closed ? 'closed' : ''} s-${w.state || 'open'}`, style: seatStyle(w.from), dataset: { seq: w.seq } },
      h('div.wl-main', who(w.from),
        h('div.wl-text', h('span', { html: rich(w.text) }), h('span.wl-src', src, h('span.seq.mono', { title: fmtTime(w.ts) }, `#${w.seq}`))),
        actions),
      vetoForm);
  }
  function paintWl() {
    const open = store.worklog.filter((w) => !w.state || w.state === 'open');
    const closed = store.worklog.filter((w) => w.state && w.state !== 'open');
    secHead(wlHead, '决策账本', 'WORKLOG', `${open.length}/${store.worklog.length}`);
    const rows = open.slice().reverse().map(wlItem);
    if (!open.length) rows.push(h('div.empty.small', '没有待审的自主决策。'));
    if (closed.length) rows.push(h('button.fold', { onclick: () => { ui.showClosedWl = !ui.showClosedWl; paintWl(); } }, `${ui.showClosedWl ? '▾' : '▸'} 已钉 ${closed.filter((w) => w.state === 'pinned').length} · 已否决 ${closed.filter((w) => w.state === 'vetoed').length}`));
    if (ui.showClosedWl) for (const w of closed.slice().reverse()) rows.push(wlItem(w));
    swap(wlEl, rows);
  }

  /* ---------- stream */
  function paintFilter() {
    const cur = filterSeat.value;
    fill(filterSeat, h('option', { value: '' }, '全部席位'), h('option', { value: 'you' }, '你'), store.seats.map((s) => h('option', { value: s.id }, s.id)));
    filterSeat.value = cur;
  }
  function paintStream() {
    const f = filterSeat.value;
    const list = store.entries.filter((e) => (!hideMarks.checked || e.kind !== 'mark') && (!f || e.from === f || (Array.isArray(e.to) && e.to.includes(f))));
    const rows = list.slice(-400).map((e) => entryView(e, store, { dim: e.state === 'vetoed' || e.state === 'removed' || e.kind === 'mark' }));
    if (!rows.length) rows.push(h('div.empty', '黑板还是空的。'));
    swap(stream, rows);
    stickStream();
  }
  const stickStream = autoStick(stream);
  hideMarks.addEventListener('change', paintStream);
  filterSeat.addEventListener('change', paintStream);

  function paintCounts() {
    const openAsks = store.asks.filter((a) => a.state !== 'resolved').length;
    fill(counts, 
      h('span', `${store.entries.length} 条`),
      openAsks ? h('span.cnt-ask', `${openAsks} 待拍板`) : null);
  }

  const paintAll = debounce(() => { paintPins(); paintAsks(); paintProps(); paintWl(); paintCounts(); }, 16);
  store.on('board', paintAll);
  store.on('entries', () => { paintStream(); paintCounts(); });
  store.on('seats', paintFilter);
  store.on('jump', (seq) => {
    hideMarks.checked = false; filterSeat.value = ''; paintStream();
    const el = stream.querySelector(`.entry[data-seq="${seq}"]`);
    if (!el) { toast(`#${seq} 不在当前流里`, 'warn'); return; }
    el.scrollIntoView({ block: 'center', behavior: 'smooth' });
    el.classList.remove('flash'); void el.offsetWidth; el.classList.add('flash');
  });
  paintFilter(); paintPins(); paintAsks(); paintProps(); paintWl(); paintCounts(); paintStream();
}
