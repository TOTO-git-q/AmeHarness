// 编排拓扑: an indented tree of seats (sub-sessions) under the tree root (the chat head). Cards carry only the name;
// everything else is drawn: running = bouncing avatar + dots, queue = envelopes, waiting on a lock = hourglass,
// asks for you = yellow "!", leases = a stack of old cards behind, load = a cell gauge, cache = a flame (warm) or a snowflake (cold).
// Under each node only its newest undecided decision is open; the other undecided ones are dots (hover = the sentence,
// click = open them all); pinned and vetoed ones take no room here at all (they live in the ledger / the pins).
// Connectors/pulses are drawn by wires.js from the DOM rects this module lays out.
import { h, fill, seatColor, icon, tsMs } from './util.js';
import { avatar, meters, typing, envelopes, seatTip, kv, asksForYou } from './seatviz.js';
import { modelDisplay } from './modelpicker.js';
import { tip } from './tip.js';
import { toast } from './toast.js';
import { findWin, onWinChange, seatNickname, toggleWindow } from './windows.js';
import { opsFor, opKey } from './words.js';
import { initStanding } from './standing.js';

export const INDENT = 36;
export const GUTTER = 44; // left wire gutter of the tree (lanes between a trunk and its children live here)

export function initTopo(root, store, ui) {
  const pinsStrip = h('div.pins-strip');
  const relayBtn = h('button.ngo-btn.tool-btn.relay-btn', icon('clock', 16), h('span', '时间线'));
  tip(relayBtn, () => h('div.tip-text', '时间线'));
  relayBtn.onclick = () => toggleWindow('relay', () => ui.openWindow('relay', relayBtn));
  const head = h('div.topo-head', h('div.root-port-gap'), pinsStrip, relayBtn);
  const addMini = h('button.ngo-btn.tool-btn.topo-add-mini', { type: 'button' }, h('span.plus'));
  tip(addMini, () => h('div.tip-text', '新建 Agent'));
  addMini.onclick = () => toggleWindow('seatform', () => ui.openWindow('seatform', addMini, {}), (w) => !w._editId);
  const paintWindows = () => {
    const form = findWin('seatform');
    for (const [btn, active] of [[relayBtn, !!findWin('relay')], [addMini, !!form && !form._editId]]) {
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-pressed', String(active));
    }
  };
  onWinChange(paintWindows);
  paintWindows();
  head.append(addMini);
  const tree = h('div.topo-tree');
  // under the seats (who there is): what is in flight and what waits (standing.js)
  const standing = h('div.standing', { hidden: true });
  const scroll = h('div.topo-scroll', tree, standing);
  root.append(head, scroll);
  initStanding(standing, store, ui);
  const S = { order: [], hover: null, selected: null, popped: new Set(), poppedPins: new Set(), firstPaint: true, expanded: new Set() };
  ui.topo = { scroll, tree, gutter: GUTTER, get order() { return S.order; }, select, get selected() { return S.selected; }, get hover() { return S.hover; }, markActive: () => markActive(), paint: () => paint() };

  /* ---------------------------------------------------------------- layout order (DFS) */
  function layout() {
    const T = store.topology;
    const rootId = store.root;
    const ids = new Set(T.seats.map((s) => s.id));
    const kids = new Map();
    const created = (s) => tsMs(s.created) ?? 0;
    const seatIdx = new Map(store.seats.map((s, i) => [s.id, i]));
    for (const s of T.seats) {
      if (s.id === rootId) continue;
      // a fork hangs under its source (drawn as a side branch); everything else under its spawn parent; unknown -> root
      const fork = s.forked_from && ids.has(s.forked_from.seat) ? s.forked_from.seat : null;
      const par = fork || (s.parent_seat && ids.has(s.parent_seat) ? s.parent_seat : rootId);
      if (!kids.has(par)) kids.set(par, []);
      kids.get(par).push({ s, via: fork ? 'fork' : 'spawn' });
    }
    for (const arr of kids.values()) arr.sort((a, b) => (a.via === 'fork') - (b.via === 'fork') || created(a.s) - created(b.s) || (seatIdx.get(a.s.id) ?? 0) - (seatIdx.get(b.s.id) ?? 0));
    const out = [];
    const seen = new Set([rootId]);
    const walk = (pid, depth) => {
      for (const { s, via } of kids.get(pid) || []) {
        if (seen.has(s.id)) continue;
        seen.add(s.id);
        out.push({ id: s.id, parent: pid, depth, via });
        walk(s.id, depth + 1);
      }
    };
    walk(rootId, 0);
    for (const s of T.seats) if (!seen.has(s.id) && s.id !== rootId) { seen.add(s.id); out.push({ id: s.id, parent: rootId, depth: 0, via: 'spawn' }); }
    return out;
  }

  /* ---------------------------------------------------------------- node card */
  function card(item) {
    const t = store.topoSeat(item.id) || {};
    const seat = store.seat(item.id);
    const s = seat || { id: item.id, label: t.label };
    const name = h('span.n-name', s.label || s.id);
    const nickname = seat ? seatNickname(name, store, seat) : name;
    const running = t.status === 'running';
    const av = avatar(item.id, s.label, { size: 28, running });
    seatTip(av, store, item.id);
    const old = (t.leases || []).filter((l) => !l.current);
    const stack = old.length ? h('div.lease-stack', old.slice(-3).map((_, i, a) => h('span.old-card', { style: { '--k': a.length - i } }))) : null;
    if (stack) tip(stack, () => kv((t.leases || []).map((l, i) => [`${l.current ? '▶ ' : ''}班次 ${i + 1}`, `${String(l.handle || '').slice(0, 10)}… · turns ${l.turns ?? 0}${l.reason ? ' · ' + l.reason : ''}`]), '班次'));
    const glyphs = h('span.n-glyphs',
      t.waiting_on ? h('span.hg', icon('hourglass', 16)) : null,
      envelopes((t.queue || []).length),
      running ? typing() : null);
    if (t.waiting_on) tip(glyphs, () => kv(Object.entries(t.waiting_on).map(([k, v]) => [k, String(v)]), 'waiting_on'));
    else if ((t.queue || []).length) tip(glyphs, () => kv((t.queue || []).map((q, i) => [`#${i + 1}`, 'seq ' + q]), 'queue'));
    const slot = store.seatSlotStatus?.(item.id) || null;
    const sub = slot
      ? h(`div.n-sub.slot-${slot.tone}`, slot.text)
      : h('div.n-sub', modelDisplay(store.adapters, s.harness, s.model, s.effort));
    if (slot) tip(sub, () => h('div.tip-text', slot.detail || slot.text));
    const c = h(`div.node${running ? '.running' : ''}${t.status === 'queued' ? '.queued' : ''}${slot && slot.rank <= 40 ? '.blocked' : ''}${S.selected === item.id ? '.selected' : ''}`,
      { dataset: { seat: item.id, depth: item.depth, via: item.via }, style: { '--seat': seatColor(item.id) } },
      h('div.n-av', av, asksForYou(store, item.id).length ? h('span.bang', '!') : null),
      h('div.n-body',
        h('div.n-top', nickname, s.worktree ? h('span.n-tag', '独立分支') : null, h('span.grow'), glyphs,
          seat ? meters(seat, store.adapters) : null),
        sub));
    c.addEventListener('mouseenter', () => { S.hover = item.id; applyFocus(); ui.wires(); ui.stageHint(item.id); });
    c.addEventListener('mouseleave', () => { if (S.hover === item.id) { S.hover = null; applyFocus(); ui.wires(); ui.stageHint(S.selected); } });
    c.addEventListener('click', (e) => {
      if (e.target.closest('.meters, .nick-btn, .nick-in')) return;
      const w = findWin('seat:' + item.id);
      if (w) { w.close(); if (S.selected) select(null); return; }
      select(item.id);
      ui.openSeat(item.id, c);
    });
    c.addEventListener('contextmenu', (e) => { e.preventDefault(); ui.setRecipient(item.id); });
    return h(`div.node-wrap${item.via === 'fork' ? '.forked' : ''}`, { dataset: { seat: item.id }, style: { 'margin-left': item.depth * INDENT + 'px' } }, stack, c);
  }

  /* ---------------------------------------------------------------- decisions under a node: newest undecided open, the rest dots */
  function badges(item, drafts) {
    const open = (store.state?.worklog || []).filter((w) => w.from === item.id && w.state === 'open');
    if (!open.length) return null;
    const all = S.expanded.has(item.id) && open.length > 1;
    const hasDraft = (w) => drafts.get(String(w.seq))?.seatId === item.id;
    const shown = all ? open : open.filter((w, i) => i === open.length - 1 || hasDraft(w));
    const rest = all ? [] : open.slice(0, -1).filter((w) => !hasDraft(w));
    const fold = all ? h('button.b-fold', { onclick: () => { S.expanded.delete(item.id); paint(); } }, h('span.up')) : null;
    const box = h(`div.badges${item.root ? '.root-badges' : ''}`, { dataset: { seat: item.id }, style: { 'margin-left': item.depth * INDENT + (item.root ? 0 : 24) + 'px', '--seat': seatColor(item.id) } },
      shown.map((w) => badge(w, hasDraft(w) ? drafts.get(String(w.seq)) : null)),
      rest.length ? h('div.b-dots', rest.map((w) => {
        const d = h('button.b-dot');
        tip(d, () => h('div.tip-text', w.text));
        d.onclick = () => { S.expanded.add(item.id); paint(); };
        return d;
      })) : null,
      fold);
    return box;
  }
  function badge(w, draft) {
    const fresh = !S.firstPaint && !S.popped.has(w.seq);
    S.popped.add(w.seq);
    // the buttons are the `words` policy's ops the kernel allows for this decision (words.js); an op that asks for a
    // reason opens a one-line reason field first
    const keys = opsFor(store, 'worklog', w.state).map((o) => opKey(o, (op) => (op.reason ? toggleReason(op) : doMark(op)), { disabled: store.archived }));
    const refN = h('span.ref-n');
    // "just popped": landed mid-turn and that turn is still running
    const liveNow = w.data?.live && store.turnById(w.data.turn)?.status === 'running';
    const b = h(`div.badge${fresh ? '.ngo-pop' : ''}${liveNow ? '.livebadge' : ''}`, { dataset: { seq: w.seq } },
      h('span.b-bar'), h('div.b-text', w.text), refN, h('div.b-keys', keys));
    const anchor = anchorOf(w);
    if (anchor) { b.classList.add('anchored'); if (anchor.ref) b.dataset.ref = '1'; }
    let marking = false;
    const doMark = async (op, text = '') => {
      if (store.archived || marking) return;
      marking = true;
      for (const btn of b.querySelectorAll('button')) btn.disabled = true;
      try {
        await store.api.mark({ re: w.seq, op: op.op, ...(op.run ? { run: true } : {}), ...(text ? { text } : {}) });
        b.classList.add(op.icon === 'veto' ? 'vetoed-out' : 'pinned-out');
      } catch (err) {
        toast(err.message, 'bad');
        for (const btn of b.querySelectorAll('button')) btn.disabled = false;
      } finally { marking = false; }
    };
    const openReason = (op) => {
      const inp = h('input.veto-in', { spellcheck: false, placeholder: '原因', dataset: { op: op.op } });
      const go = () => doMark(op, inp.value.trim());
      inp.addEventListener('keydown', (ev) => { if (ev.key === 'Enter' && !ev.isComposing && ev.keyCode !== 229) go(); if (ev.key === 'Escape') { ev.stopPropagation(); row.remove(); } });
      const row = h('div.veto-row', inp, h('button.ngo-btn.danger.veto-go', { onclick: go }, h('span.x'), op.label));
      b.append(row);
      return inp;
    };
    const toggleReason = (op) => {
      if (store.archived) return;
      const row = b.querySelector('.veto-row');
      if (row) { row.remove(); return; }
      openReason(op).focus();
    };
    if (draft) {
      const op = opsFor(store, 'worklog', w.state).find((o) => o.reason && o.op === draft.op) || opsFor(store, 'worklog', w.state).find((o) => o.reason);
      if (op) {
        const inp = openReason(op);
        inp.value = draft.value;
        inp.setSelectionRange(draft.selectionStart, draft.selectionEnd);
      }
    }
    if (anchor) {
      b.addEventListener('mouseenter', () => {
        const n = ui.stageAnchor(anchor, w); if (n) refN.textContent = n;
        ui.anchorLink = { seq: w.seq, path: anchor.ref ? anchor.ref.path || anchor.ref.url : anchor.path, from: w.from }; ui.wires();
      });
      b.addEventListener('mouseleave', () => { ui.stageAnchor(null); refN.textContent = ''; ui.anchorLink = null; ui.wires(); });
      b.addEventListener('click', (ev) => {
        if (ev.target.closest('button, input')) return;
        if (anchor.ref) ui.openRef(anchor.ref);
        else if (anchor.path) ui.stage?.open(anchor.path, { step: anchor.step });
      });
    }
    return b;
  }
  /** What a decision points at on the stage: its own refs, or the step its turn produced around that time. */
  function anchorOf(w) {
    const r = (w.refs || []).find((x) => x && (x.path || x.url));
    if (r) return { ref: r };
    const tid = w.data?.turn;
    if (!tid) return null;
    const t = store.turnById(tid);
    const wt = tsMs(w.ts) ?? Infinity;
    const steps = store.steps.filter((s) => s.turn === tid || (t?.steps || []).includes(s.n));
    if (!steps.length) return null;
    const before = steps.filter((s) => (tsMs(s.ts) ?? 0) <= wt + 1500);
    const st = (before.length ? before : steps)[before.length ? before.length - 1 : 0];
    const f = (st.files || []).find((x) => x.change !== 'D');
    return f ? { step: st.n, path: f.path } : null;
  }

  /* ---------------------------------------------------------------- pins: proposals stay inline; active pins live in the topbar 共识 window */
  function paintPins() {
    const pins = store.state?.pins || [];
    const proposed = pins.filter((p) => p.state === 'proposed');
    fill(pinsStrip,
      proposed.map((p) => {
        const freshPin = !S.firstPaint && !S.poppedPins.has(p.seq);
        S.poppedPins.add(p.seq);
        const st = h(`div.sticky.proposed${freshPin ? '.ngo-pop' : ''}`, { dataset: { seq: p.seq } }, h('span.st-text', p.text));
        tip(st, () => kv([['seq', p.seq], ['from', p.from], ['state', p.state], p.data?.source ? ['source', '#' + p.data.source] : null]));
        const first = opsFor(store, 'pin', p.state)[0];
        if (first) tip(st, () => h('div.tip-text', first.label));
        let busy = false;
        st.onclick = async () => {
          if (store.archived || !first || busy) return;
          busy = true;
          try { await store.api.mark({ re: p.seq, op: first.op }); }
          catch (err) { toast(err.message, 'bad'); }
          finally { busy = false; }
        };
        return st;
      }));
    pinsStrip.classList.toggle('empty', !proposed.length);
  }

  /* ---------------------------------------------------------------- paint */
  function paint() {
    const order = layout();
    S.order = order;
    // Keep any active nick input or veto reason input connected so IME composition survives state refreshes.
    const editing = tree.querySelector('.nick-in')?.closest('.node-wrap');
    const keep = !store.archived && order.some((it) => it.id === editing?.dataset.seat) ? editing : null;
    const drafts = new Map();
    for (const inp of tree.querySelectorAll('.veto-in')) {
      const { value, selectionStart, selectionEnd } = inp;
      const focused = document.activeElement === inp;
      if (value || focused) drafts.set(inp.closest('.badge').dataset.seq, {
        seatId: inp.closest('.badges').dataset.seat, value, selectionStart, selectionEnd, focused, op: inp.dataset.op,
      });
    }
    const kids = [];
    // the root's own decisions hang off the top of its trunk (its card is the chat head)
    const rootBadges = store.root && badges({ id: store.root, depth: 0, root: true }, drafts);
    if (rootBadges) kids.push(rootBadges);
    for (const it of order) {
      kids.push(keep?.dataset.seat === it.id ? keep : card(it));
      const decisions = badges(it, drafts);
      if (decisions) kids.push(decisions);
    }
    addMini.disabled = store.archived;
    if (keep) {
      for (const child of [...tree.children]) if (child !== keep) child.remove();
      const i = kids.indexOf(keep);
      keep.before(...kids.slice(0, i));
      keep.after(...kids.slice(i + 1));
    } else fill(tree, kids);
    for (const [seq, draft] of drafts) {
      if (draft.focused) tree.querySelector(`.badge[data-seq="${seq}"] .veto-in`)?.focus({ preventScroll: true });
    }
    paintPins();
    S.firstPaint = false;
    applyFocus();
    markActive();
    ui.wires();
  }
  /** Everything not wired to the focused seat steps back, so its up/downstream reads at a glance. */
  function related(id) {
    const T = store.topology;
    const set = new Set([id]);
    for (const it of S.order) { if (it.id === id) set.add(it.parent); if (it.parent === id) set.add(it.id); }
    for (const e of T.edges || []) { if (e.from === id) set.add(e.to); if (e.to === id) set.add(e.from); }
    const me = T.seats.find((x) => x.id === id);
    if (me?.waiting_on?.seat) set.add(me.waiting_on.seat);
    for (const x of T.seats) if (x.waiting_on?.seat === id) set.add(x.id);
    return set;
  }
  function applyFocus() {
    const f = S.hover || S.selected || null;
    const rel = f ? related(f) : null;
    tree.classList.toggle('focusing', !!f);
    for (const el of tree.querySelectorAll('.node-wrap, .badges')) el.classList.toggle('dim', !!rel && !rel.has(el.dataset.seat));
    for (const el of tree.querySelectorAll('.node')) el.classList.toggle('focus', el.dataset.seat === f);
  }
  ui.topo.related = related;
  /** The seat the left column is talking to (other than the root) wears a ring here too. */
  function markActive() {
    const a = ui.chat?.activeId;
    for (const n of tree.querySelectorAll('.node')) n.classList.toggle('talking', !!a && a !== store.root && n.dataset.seat === a);
  }
  function select(id) { S.selected = id || null; tree.querySelectorAll('.node').forEach((n) => n.classList.toggle('selected', n.dataset.seat === id)); applyFocus(); ui.wires(); ui.stageHint(S.selected); }
  scroll.addEventListener('scroll', () => ui.wires());
  pinsStrip.addEventListener('wheel', (e) => { if (Math.abs(e.deltaY) > Math.abs(e.deltaX)) { pinsStrip.scrollLeft += e.deltaY; e.preventDefault(); } }, { passive: false });
  let slotSig = '';
  const curSlotSig = () => S.order.map((it) => {
    const slot = store.seatSlotStatus?.(it.id);
    return it.id + ':' + (slot ? slot.kind + ':' + slot.text : '');
  }).join('|');
  store.on('state', () => { slotSig = curSlotSig(); paint(); });
  store.on('live', () => { const sig = curSlotSig(); if (sig !== slotSig) { slotSig = sig; paint(); } });
  store.on('browser', () => { const sig = curSlotSig(); if (sig !== slotSig) { slotSig = sig; paint(); } });
  store.on('session-switched', () => {
    S.hover = null; S.selected = null; S.popped.clear(); S.poppedPins.clear(); S.expanded.clear(); S.firstPaint = true;
    slotSig = '';
    paint();
  });
  paint();
  return { paint };
}
