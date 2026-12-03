// Second-level windows. Here (and only from here on) exact numbers may be written out; raw field names stay in the
// third-level inspector. Windows take their content's size (capped) and open next to what was clicked.
import { h, fill, HUMAN, seatColor, seatHex, cssVar, icon, fmtNum, fmtBytes, fmtTime, fmtDur, tsMs, basename, glyph, pxImg, rafThrottle } from './util.js';
import { openWindow, findWin, menu, workWidth, toggleWindow, inlineNickname, seatNickname } from './windows.js';
import { avatar, kv, loadFrac, cacheTemp, thermo, tempVar, capOf, barGraph, statusRow, turnLoad, turnHit, turnCost, fmtCost, toolCells } from './seatviz.js';
import { tip } from './tip.js';
import { toast } from './toast.js';
import { turnNum, reduceTopology, Api } from './api.js';
import { createModelPicker, catalogOf, modelOf, effortsOf, modelName, modelDisplay, accessOf, labelFollowsModel } from './modelpicker.js';
import { receiptCard } from './receipt.js';
import { stateWord, plainWord, stateGroups, opsFor, opKey } from './words.js';

export function open(name, store, ui, origin, opts = {}) {
  if (name === 'pins' || name === 'ledger') return openPinsAndLedgerWin(store, ui, origin, opts, name);
  const f = { relay: openRelayWin, sessions: openSessionsWin, hub: openHubWin, newsession: openNewSessionWin, step: openStepWin, seatform: openSeatForm, kit: openKitWin, approvals: openOpsOverviewWin, providers: openProvidersWin }[name];
  if (!f) { toast(name, 'warn'); return null; }
  return f(store, ui, origin, opts);
}

const tabs = (names, cur, on) => h('div.ngo-tabs.win-tabs', names.map(([k, label]) => h(`button.ngo-tab${k === cur ? '.active' : ''}`, { onclick: () => on(k) }, label)));
const sec = (title, ...kids) => h('div.w-sec', h('div.ngo-h', title), ...kids);
const confirmBtn = (label, cls, fn, confirmLabel) => {
  const b = h(`button.ngo-btn${cls ? '.' + cls : ''}`, label);
  let armed = false, t = null;
  b.onclick = async () => {
    if (!armed) { armed = true; b.classList.add('armed'); b.textContent = confirmLabel || '确认？'; t = setTimeout(() => { armed = false; b.classList.remove('armed'); b.textContent = label; }, 3500); return; }
    clearTimeout(t); b.disabled = true;
    try { await fn(); } catch (e) { toast(e.message, 'bad'); }
    b.disabled = false; armed = false; b.classList.remove('armed'); b.textContent = label;
  };
  return b;
};
const guard = async (p, ok) => { try { const r = await p; if (ok) toast(ok, 'ok', 2200); return r; } catch (e) { toast(e.message, 'bad'); return undefined; } };
function winLoading(label = '加载中…') {
  return h('div.win-loading',
    h('div.win-loading-msg', h('span.typing', h('i'), h('i'), h('i')), h('span', label)),
    h('div.win-loading-bars', h('i'), h('i'), h('i'), h('i')));
}

/* ================================================================ 席位窗 */
export function openSeatWin(store, ui, id, origin, tab = 'track') {
  const seat = store.seat(id);
  if (!seat) return null;
  const headEl = h('div.sw-head');
  const body = h('div.seat-win', headEl);
  const w = openWindow({ id: 'seat:' + id, title: seat.label || id, icon: 'user', body, origin, fit: true, minW: 500, maxW: 780, maxH: window.innerHeight - 60, flush: true, at: origin ? 'below' : 'work',
    onClose: () => { if (ui.topo?.selected === id) ui.topo.select(null); } });
  let cur = tab || 'track';
  const paintHead = () => {
    const s = store.seat(id);
    if (!s || (!store.archived && headEl.querySelector('.nick-in'))) return;
    const t = store.topoSeat(id) || {};
    const rawBtn = h('button.ngo-btn.text.sw-raw', { onclick: () => ui.inspectJSON(`${store.label(id)} › 席位`, store.seat(id)) }, '原始字段 ›');
    w.setTitle(s.label || id);
    fill(headEl,
      avatar(id, s.label, { size: 40, running: t.status === 'running' }),
      h('div.sw-id', h('div.nick-row', seatNickname(h('div.sw-name', s.label || id), store, s, paintHead, w.setTitle)), h('div.sw-param', [modelDisplay(store.adapters, s.harness, s.model, s.effort), accessOf(store.adapters?.[s.harness]).find((a) => a.key === s.access)?.label || s.access, s.worktree ? '独立分支' : null].filter(Boolean).join(' · '))),
      h('span.grow'),
      h('div.sw-acts', h('button.ngo-btn.sw-talk', { onclick: () => { ui.setRecipient(id); w.close(); } }, icon('send', 16), '在左栏和它对话'), rawBtn));
  };
  const seatTabs = [['track', '轨迹'], ['shifts', '历史'], ['ops', '操作']];
  const tabBar = tabs(seatTabs, cur, (key) => { cur = key; paint(true); });
  const page = h('div.sw-page');
  let status = null;
  let opsSync = null;
  let trackScrollSticky = true;
  page.addEventListener('scroll', () => {
    if (cur !== 'track') return;
    trackScrollSticky = page.scrollHeight - page.scrollTop - page.clientHeight < 28;
  }, { passive: true });
  body.append(tabBar, page);
  const paint = (tabSwitched = false) => {
    if (!store.seat(id)) { w.close(); return; }
    paintHead();
    body.classList.toggle('wide', cur === 'shifts');
    const nextStatus = statusPanel(store, ui, id);
    if (status) status.replaceWith(nextStatus);
    else body.insertBefore(nextStatus, tabBar);
    status = nextStatus;
    seatTabs.forEach(([key], i) => tabBar.children[i].classList.toggle('active', key === cur));
    if (cur === 'ops' && !tabSwitched && opsSync && page.querySelector('.ops')) {
      opsSync();
      return;
    }
    opsSync = null;
    if (cur === 'track') {
      trackTab(page, store, ui, id, tabSwitched || trackScrollSticky);
    } else {
      page.replaceChildren();
      if (cur === 'shifts') shiftsTab(page, store, ui, id);
      else opsSync = opsTab(page, store, ui, id, w);
    }
  };
  paint(true);
  w.own(store.on('state', () => { if (body.isConnected) paint(false); }));
  w.own(store.on('live', rafThrottle((L) => { if (L.seat === id && cur === 'track' && document.body.contains(body)) paint(false); })));
  return w;
}

/** The seat's gauges as TaskManager rows: picture · Chinese label · big value over a grey denominator · per-turn bars. */
function statusPanel(store, ui, id) {
  const s = store.seat(id);
  const t = store.topoSeat(id) || {};
  const turns = (store.state?.turns || []).filter((x) => x.seat === id).sort((a, b) => turnNum(a.id) - turnNum(b.id));
  const L = loadFrac(s, store.adapters), T = cacheTemp(s, store.adapters);
  const cap = capOf(s, store.adapters);
  const turnTip = (k, extra) => () => { const x = turns[k]; return x ? kv([['turn', x.id], ['status', x.status], ...extra(x)]) : null; };
  const inspect = (k) => turns[k] && ui.inspectTurn(turns[k].id, 'usage');
  const running = (k) => turns[k]?.status === 'running' || turns[k]?.status === 'queued';

  // while a turn runs, the context number is the one the last finished turn left (most CLIs report usage when a turn
  // ends): shown paler, with the reason on hover, so it is not read as live
  const seatBusy = !!s.running;
  const ctxVal = h(`span${seatBusy ? '.st-stale' : ''}`, L.ctx == null ? '统计中' : fmtNum(L.ctx));
  if (seatBusy) tip(ctxVal, () => h('div.tip-text', '上一轮结束时的数，这一轮跑完更新'));
  const ctxRow = statusRow(pxImg('/ui/img/database.png', 32), '上下文', ctxVal, cap ? ' / ' + fmtNum(cap) : null,
    barGraph(turns.map((x) => (x.usage ? turnLoad(x) : null)), { tips: (k) => turnTip(k, (x) => [['tokens', fmtNum(turnLoad(x))]])(), onClick: inspect, hot: running }));
  const left = T.left ?? null;
  const cacheVal = T.bucket === 'none' ? '—' : T.bucket === 'unknown' ? '未知' : seatBusy ? '热' : left != null ? fmtDur(left) : s.cache === 'hot' ? '热' : '冷';
  // the row's own clock icon already says "cache"; the bar alone shows how much warmth is left
  const countdown = T.bucket === 'none' || T.bucket === 'unknown' ? null : h('div.st-count', h('div.ngo-progress.st-bar', h('i', { style: { width: Math.round((T.warm || 0) * 100) + '%', background: `var(${tempVar(T.bucket)})` } })));
  const cacheRow = statusRow(icon('clock', 32), '缓存 · 距变冷', cacheVal, T.ttl ? ' / ' + fmtDur(T.ttl) : null,
    barGraph(turns.map((x) => turnHit(x)), { max: 1, tips: (k) => turnTip(k, (x) => [['命中', turnHit(x) == null ? '—' : (turnHit(x) * 100).toFixed(1) + '%']])(), onClick: inspect, hot: running }), countdown);
  const q = t.queue || [];
  const qEntries = q.map((seq) => store.entries.find((e) => e.seq === seq) || { seq, from: null });
  const queueRow = statusRow(icon('mail', 32), '待办', String(q.length), null,
    h('div.st-envs', qEntries.length ? qEntries.map((e) => { const v = h('span.st-env', { style: { '--seat': e.from ? seatColor(e.from) : 'var(--ngo-line-soft)' } }); tip(v, () => kv([['seq', '#' + e.seq], ['from', e.from || '—'], ['text', (e.text || '').slice(0, 80)]])); return v; }) : h('span.st-none')));
  const leases = t.leases || [];
  const curLease = leases.findIndex((l) => l.current);
  const onLease = curLease >= 0 ? leaseTurns(store, id, leases)[curLease] : [];
  const pend = turns.filter((x) => (x.status === 'queued' || x.status === 'running') && !onLease.includes(x));
  const shiftRow = statusRow(icon('calendar', 32), '当前班次', curLease >= 0 ? `第 ${curLease + 1} 班` : '—', leases.length ? ` / ${leases.length}` : null,
    h('div.st-cells', [...onLease, ...pend].map((x) => {
      const c = h(`button.st-cell${x.status === 'running' ? '.running' : ''}${x.status === 'queued' ? '.queued' : ''}`, { style: { '--seat': seatColor(id) } });
      tip(c, () => kv([['turn', x.id], ['status', x.status], ['started', fmtTime(x.started)]]));
      c.onclick = () => ui.inspectTurn(x.id, 'prompt');
      return c;
    })));
  const costs = turns.map(turnCost);
  const costRow = costs.some((c) => c != null) ? statusRow(icon('notebook', 32), '花费 · 按 API 价折算', fmtCost(costs.reduce((a, c) => a + (c || 0), 0)), null,
    barGraph(costs, { tips: (k) => turnTip(k, (x) => [['花费', fmtCost(turnCost(x))], ['命中', turnHit(x) == null ? '—' : (turnHit(x) * 100).toFixed(1) + '%']])(), onClick: inspect, hot: running })) : null;
  return h('div.ngo-status.sw-status', ctxRow, cacheRow, costRow, queueRow, shiftRow);
}

/** Which turns ran on which lease: by handle first, then by time window. */
function leaseTurns(store, id, leases) {
  const turns = (store.state?.turns || []).filter((x) => x.seat === id).sort((a, b) => turnNum(a.id) - turnNum(b.id));
  const by = leases.map(() => []);
  for (const tt of turns) {
    const hs = [tt.lease_after?.handle, tt.lease_before?.handle].filter(Boolean);
    let k = leases.findIndex((l) => hs.includes(l.handle));
    if (k < 0) { const ts = tsMs(tt.started) ?? 0; k = leases.findIndex((l) => ts >= (tsMs(l.born) ?? 0) - 2000 && (!l.ended || ts <= (tsMs(l.ended) ?? 0) + 2000)); }
    if (k >= 0) by[k].push(tt);
  }
  return by;
}

function trackTab(page, store, ui, id, scrollToBottom = false) {
  const turns = (store.state?.turns || []).filter((t) => t.seat === id).sort((a, b) => turnNum(a.id) - turnNum(b.id));
  const entries = new Map(store.entries.map((e) => [e.seq, e]));
  if (!turns.length) { fill(page, h('div.w-empty', avatar(id, store.label(id), { size: 40 }))); return; }
  let track = page.querySelector('.track');
  const prevTop = page.scrollTop;
  const existing = new Map(track ? [...track.querySelectorAll('.tt')].map((el) => [el.dataset.turn, el]) : []);
  if (!track) { track = h('div.track'); fill(page, track); }
  const cards = turns.map((t) => {
    const trig = entries.get(t.trigger);
    const rep = entries.get(t.reply_seq);
    const L = store.live.get(t.id);
    const tools = L ? L.tools : (t._tools || null);
    const repBody = rep ? store.shown(rep.text, rep.from) || rep.text : '';
    const liveBody = L ? (store.shown(L.text, L.seat).split(/\n{2,}/).filter((x) => x.trim()).pop() || '') : '';
    const steps = (t.steps || []).map((n) => store.steps.find((s) => s.n === n)).filter(Boolean);
    const sig = JSON.stringify([t.status, rep?.seq || null, repBody.length, L ? liveBody.length + ':' + L.tools.length + ':' + (L.cmdTail?.length || 0) + ':' + (L.tabNavigated?.url || '') : '', steps.length, (tools || []).length]);
    const prev = existing.get(t.id);
    if (prev && prev.dataset.sig === sig) return prev;
    const card = h(`div.tt${t.status === 'running' ? '.running' : ''}${t.status === 'queued' ? '.queued' : ''}`, { dataset: { turn: t.id, sig } },
      h('div.tt-trig', trig ? avatar(trig.from, store.label(trig.from), { size: 20 }) : h('span.av.ghost'), h('div.tt-text', trig ? store.shown(trig.text, trig.from) || trig.text : '—')),
      h('div.tt-mid',
        h('span.work-strip', { style: { '--seat': seatColor(id) } }, toolCells(tools || [], { tipFor: toolTip })),
        diamonds(steps, id, ui),
        h('span.grow'),
        h('button.ngo-btn.text.tt-id', { onclick: () => ui.inspectTurn(t.id, 'prompt') }, t.id)),
      rep ? (receiptCard(rep, ui) || h('div.tt-reply.reading', repBody)) : L ? h('div.tt-reply.live', liveBody || h('span.typing', h('i'), h('i'), h('i'))) : null,
      L?.cmdTail?.length ? h('pre.tt-cmd-tail', L.cmdTail.slice(-3).join('\n')) : null);
    tip(card.querySelector('.tt-id'), () => kv([['status', t.status], ['model', t.model], ['effort', t.effort], ['mode', t.mode], ['trigger', t.trigger != null ? '#' + t.trigger : '—'], ['trigger_from', t.trigger_from], t.parent_turn ? ['parent_turn', t.parent_turn] : null, t.hop != null ? ['hop', t.hop] : null, ['signals', (t.signals || []).join(' ') || '—'], ['started', fmtTime(t.started)], ['ended', fmtTime(t.ended)]]));
    if (!tools && !L) loadTools(store, t, card);
    return card;
  });
  if (cards.length !== track.children.length || cards.some((c, i) => track.children[i] !== c)) track.replaceChildren(...cards);
  if (scrollToBottom) requestAnimationFrame(() => { page.scrollTop = page.scrollHeight; });
  else page.scrollTop = prevTop;
}
async function loadTools(store, t, card) {
  if (t._loadingTools) return;
  t._loadingTools = true;
  try {
    const evs = await store.api.turnLive(t.id).catch(() => []);
    t._tools = evs.filter((e) => e.ev === 'tool' || e.ev === 'subagent').map((e) => ({ name: e.data?.name || e.data?.summary || e.text, text: e.text, done: true, subagent: e.ev === 'subagent' }));
    const row = card.querySelector('.ws-cells');
    if (row) row.replaceWith(toolCells(t._tools, { tipFor: toolTip }));
  } finally { t._loadingTools = false; }
}
const toolTip = (x) => kv([['tool', x.name || '—'], ['', x.text || '']]);
/** The steps a turn wrote, newest last: the last 8 as diamonds (click = review that step), older ones as "+N" (click =
 *  the relay timeline, where every step is), so a turn that touched many files keeps to one line. */
function diamonds(steps, id, ui) {
  const shown = steps.slice(-8);
  const older = steps.length - shown.length;
  const more = older > 0 ? h('button.ngo-btn.text.dia-more', { onclick: (ev) => ui.openWindow('relay', ev.currentTarget) }, `+${older}`) : null;
  return h('span.diamonds', more, shown.map((s) => {
    const d = h('button.diamond', { style: { '--seat': seatColor(id) } });
    tip(d, () => kv([['step', s.n], ['label', s.label], ...(s.files || []).slice(0, 4).map((f) => [f.change, basename(f.path)])]));
    d.onclick = () => ui.stage.review(s.n);
    return d;
  }));
}

/** 班次: the lease handover chain. One section per lease, one cell per turn it ran (click = that turn's inspector);
 *  the current lease in the seat's colour, older ones grey; the handover reason rides the arrow between sections;
 *  a fork's source joins the first section from above. */
function shiftsTab(page, store, ui, id) {
  const s = store.seat(id);
  const t = store.topoSeat(id) || {};
  const leases = (t.leases && t.leases.length ? t.leases : [...(s.past_leases || []).map((l) => ({ ...l, current: false })), ...(s.lease?.handle ? [{ ...s.lease, current: true }] : [])]);
  const turns = (store.state?.turns || []).filter((x) => x.seat === id).sort((a, b) => turnNum(a.id) - turnNum(b.id));
  const byLease = leaseTurns(store, id, leases);
  const placed = new Set(byLease.flat().map((x) => x.id));
  const pending = turns.filter((x) => !placed.has(x.id) && (x.status === 'queued' || x.status === 'running'));
  if (!leases.length && !pending.length) { fill(page, h('div.w-empty')); return; }
  const cell = (tt, cls = '') => {
    const c = h(`button.sh-cell${cls}${tt.status === 'running' ? '.running' : ''}${tt.status === 'queued' ? '.queued' : ''}`, { style: { '--seat': seatColor(id) } });
    tip(c, () => kv([['turn', tt.id], ['status', tt.status], ['mode', tt.mode], ['started', fmtTime(tt.started)], tt.waiting_on ? ['waiting_on', JSON.stringify(tt.waiting_on)] : null]));
    c.onclick = () => ui.inspectTurn(tt.id, 'prompt');
    return c;
  };
  const chain = h('div.sh-chain');
  leases.forEach((l, i) => {
    if (i > 0) {
      const why = leases[i - 1].reason || '';
      const link = h('div.sh-link', h('span.sh-why', why || '—'), h('span.sh-arrow'));
      tip(link, () => kv([['reason', why || '—'], ['ended', fmtTime(leases[i - 1].ended)]], '换班'));
      chain.append(link);
    }
    const own = byLease[i];
    const extra = l.current ? pending : [];
    const n = Math.max(own.length + extra.length, l.turns || 0, 1);
    const cells = [...own.map((x) => cell(x)), ...extra.map((x) => cell(x, '.pending')),
      ...Array.from({ length: Math.max(0, n - own.length - extra.length) }, () => h('span.sh-cell.ghost'))];
    const seg = h(`div.sh-seg${l.current ? '.current' : ''}`, { style: { '--seat': seatColor(id) } },
      h('div.sh-h', h('span', `第 ${i + 1} 班`), h('span.sh-n', `${own.length || l.turns || 0} 回合`)),
      h('div.sh-cells', cells));
    tip(seg.querySelector('.sh-h'), () => kv([['handle', l.handle], ['born', fmtTime(l.born)], ['ended', l.ended ? fmtTime(l.ended) : '—'], ['turns', l.turns ?? 0], ['reason', l.reason || '—']], l.current ? '当前班次' : '旧班次'));
    seg.querySelector('.sh-h').onclick = () => ui.inspectJSON(`${store.label(id)} › 班次 ${i + 1}`, l);
    chain.append(seg);
  });
  if (pending.length && !leases.some((l) => l.current)) {
    // the next lease has not begun yet: its queued / starting turns wait in a dashed section after the last handover
    if (leases.length) {
      const why = leases[leases.length - 1].reason || '';
      const link = h('div.sh-link', h('span.sh-why', why || '—'), h('span.sh-arrow'));
      tip(link, () => kv([['reason', why || '—'], ['ended', fmtTime(leases[leases.length - 1].ended)]], '换班'));
      chain.append(link);
    }
    chain.append(h('div.sh-seg.current.next', { style: { '--seat': seatColor(id) } }, h('div.sh-h', h('span', `第 ${leases.length + 1} 班`), h('span.sh-n', '…')), h('div.sh-cells', pending.map((x) => cell(x, '.pending')))));
  }
  let fork = null;
  if (s.forked_from && s.forked_from.seat) {
    const src = s.forked_from.seat;
    fork = h('div.sh-fork', { style: { '--seat': seatColor(src) } }, avatar(src, store.label(src), { size: 24 }), h('span.sh-fork-name', `从 ${store.label(src)} 分叉`), h('span.sh-fork-line'));
    tip(fork, () => kv(Object.entries(s.forked_from).map(([k, v]) => [k, String(v)]), 'forked_from'));
  }
  fill(page, h(`div.shifts${fork ? '.has-fork' : ''}`, fork, chain));
}

function opsTab(page, store, ui, id, win) {
  const s = store.seat(id);
  const ro = store.archived;
  const picker = createModelPicker({
    adapters: store.adapters, quotas: store.quotas, harness: s.harness, model: s.model || '', effort: s.effort || '', compact: true, lockHarness: true,
    onConfigureApi: (pid, el) => ui.openProviders?.(pid, el || page),
    onRefreshModels: async () => {
      const next = await store.refreshAdapters?.(true);
      if (next) picker.setAdapters(next);
      return next;
    },
  });
  const textIn = h('textarea.ngo-textarea', { rows: 2, spellcheck: false, placeholder: '补充指令' });
  const reasonIn = h('input.ngo-input', { spellcheck: false, placeholder: '换班原因' });
  const forkId = h('input.ngo-input', { value: `${id}-b`, spellcheck: false });
  const forkLabel = h('input.ngo-input', { value: `${s.label || id}′`, spellcheck: false });
  const mySteps = store.steps.filter((x) => x.seat === id);
  const stepSel = h('select.ngo-select', mySteps.map((x) => h('option', { value: x.n }, `#${x.n} · ${x.label || ''}`.slice(0, 60))));
  const runBtn = h('button.ngo-btn.primary', { disabled: ro, onclick: () => {
    const v = picker.value;
    return guard(store.api.run(id, { text: textIn.value.trim() || undefined, model: v.model || undefined, effort: v.effort }), `▶ 已让 ${store.label(id)} 跑一回合`);
  } }, icon('play', 16), '跑一回合');
  const stopBtn = h('button.ngo-btn.danger', { onclick: () => guard(store.api.stop(id, (store.topoSeat(id) || {}).running_turn || null), '■ 已请求停止') }, h('i.sq'), '暂停 / 停止');
  const contBtn = h('button.ngo-btn', { onclick: () => guard(store.api.run(id, {}), '▶ 已接续排队') }, icon('mail', 16), '接续排队');
  const clearBtn = h('button.ngo-btn', { onclick: () => guard(store.api.clearQueue(id), '✓ 队列已清空') }, '清空队列');
  const forkBtn = h('button.ngo-btn', { disabled: ro, onclick: () => guard(store.api.fork(id, { id: forkId.value.trim(), label: forkLabel.value.trim() }), '⑂ 已分叉') }, icon('share', 16), '分叉');
  const setLeadBtn = h('button.ngo-btn', { onclick: () => guard(store.api.patchSession({ lead: id }), '✓ 已设为主控') }, icon('home', 16), '设为主控');
  const syncControls = () => {
    const t = store.topoSeat(id) || {};
    const busy = t.status === 'running' || t.status === 'queued';
    const qLen = (t.queue || []).length;
    const archived = store.archived;
    runBtn.disabled = archived;
    stopBtn.disabled = archived || !busy;
    contBtn.disabled = archived || !qLen;
    clearBtn.disabled = archived || !qLen;
    forkBtn.disabled = archived;
    setLeadBtn.disabled = archived || store.session.lead === id;
  };
  syncControls();
  win?.own(store.on('adapters', () => { if (page.isConnected && store.adapters) picker.setAdapters(store.adapters); }));
  const wt = s.worktree || s.worktree_dir ? h('div.wt-box', h('div.wt-line', '正在读取分支状态…')) : null;
  const hasBrowser = !!store.adapters?.[s.harness]?.capabilities?.browser || (store.browser?.bindings || []).some((b) => b.seat_id === id);
  const browserBox = hasBrowser ? h('div.browser-view') : null;
  fill(page, h('div.ops',
    sec('本回合覆盖', picker.el,
      h('div.form-grid.fg-top', h('label.ngo-label', '补一句'), textIn),
      h('div.ops-row', runBtn)),
    sec('运行', h('div.ops-row', stopBtn, contBtn, clearBtn)),
    wt ? sec('独立分支', wt) : null,
    browserBox ? sec('浏览器预览与接管', browserBox) : null,
    sec('换班', h('div.form-grid', h('label.ngo-label', '原因'), reasonIn), h('div.ops-row', confirmBtn('换班', '', () => store.api.release(id, reasonIn.value.trim() || undefined), '确认换班'))),
    sec('分叉', h('div.form-grid', h('label.ngo-label', '新席位 ID'), forkId, h('label.ngo-label', '昵称'), forkLabel),
      h('div.ops-row', forkBtn)),
    mySteps.length ? sec('回退到某一步前', h('div.ops-row', stepSel, confirmBtn('回退', 'danger', async () => {
      const n = Number(stepSel.value);
      const before = store.steps.filter((x) => x.n < n).pop();
      if (!before) throw new Error('这一步之前没有更早的版本');
      const res = await store.api.restore(before.n, store.steps.find((x) => x.n === n).files.map((f) => f.path));
      const skipped = res?.skipped || [];
      if (skipped.length) toast(`已回退到 #${before.n}，跳过 ${skipped.length} 个文件：${skipped.slice(0, 3).map(basename).join('、')}`, 'warn', 8000);
      else toast(`↶ 已回退到 #${before.n}`, 'ok');
    }, '确认回退'))) : null,
    (s.mounts || []).some((m) => /^kit\//.test(m)) ? sec('挂载的档案', h('div.ops-row', (s.mounts || []).filter((m) => /^kit\//.test(m)).map((m) =>
      h('button.ngo-btn', { onclick: () => toggleWindow('kit', () => ui.openWindow('kit', null, { name: m.slice(4) }), (w) => w._kitName === m.slice(4)) }, icon('notebook', 16), m.slice(4))))) : null,
    sec('席位',
      h('div.ops-row',
        setLeadBtn,
        h('button.ngo-btn', { onclick: () => toggleWindow('seatform', () => ui.openWindow('seatform', null, { id }), (w) => w._editId === id) }, icon('edit', 16), '编辑配置'),
        confirmBtn('删除席位', 'danger', () => deleteSeatFlow(store, ui, id, win), '确认删除'))),
  ));
  if (wt) worktreePanel(wt, store, ui, id);
  if (browserBox) browserPanel(browserBox, store, id);
  return syncControls;
}
async function browserPanel(box, store, seatId) {
  const st = await store.refreshBrowser().catch(() => null);
  if (!box.isConnected) return;
  const instances = st?.instances || [];
  const bindings = (st?.bindings || []).filter((b) => b.seat_id === seatId && (!b.session_id || b.session_id === store.sid));
  const b = bindings[0] || null;
  const inst = (b ? instances.find((i) => i.id === b.instance_id) : null) || instances[0] || null;
  const liveNav = [...(store.live?.values?.() || [])].find((L) => L.seat === seatId && L.tabNavigated)?.tabNavigated || null;
  const stateLabel = !b ? '未绑定'
    : b.takeover_active ? '人工接管中'
      : b.submission_state === 'auth_or_captcha_needed' ? '待人工验证'
        : (b.needs_reconciliation || b.submission_state === 'needs_reconciliation' || liveNav?.needs_reconciliation) ? '待核对'
          : '自动托管';
  const warnBadge = !!(b && (b.takeover_active || b.submission_state === 'auth_or_captcha_needed' || b.needs_reconciliation || b.submission_state === 'needs_reconciliation' || liveNav?.needs_reconciliation));
  const frameImg = h('img.browser-frame', { hidden: true, alt: '' });
  const loadFrame = async () => {
    if (!b) return;
    try {
      const r = await store.api.browserFrame(b.id);
      if (r?.frame?.data_base64) {
        frameImg.src = `data:${r.frame.mime || 'image/png'};base64,${r.frame.data_base64}`;
        frameImg.hidden = false;
      }
    } catch (e) { toast(e.message, 'bad'); }
  };
  const pageUrl = liveNav?.url || b?.page_url || '';
  fill(box,
    h('div.v2-row',
      h('span.v2-badge', inst ? `实例 ${inst.id}` : '未启动'),
      h(`span.v2-badge${warnBadge ? '.warn' : ''}`, stateLabel),
      pageUrl ? h('span', String(pageUrl).slice(0, 60)) : null),
    h('div.ops-row',
      !inst ? h('button.ngo-btn.primary', { onclick: () => guard(store.api.browserStart().then(() => browserPanel(box, store, seatId))) }, '启动浏览器')
        : h('button.ngo-btn.danger', { onclick: () => guard(store.api.browserStop(inst.id).then(() => browserPanel(box, store, seatId))) }, '关闭浏览器'),
      b ? h('button.ngo-btn', { onclick: loadFrame }, icon('refresh', 16), '刷新画面') : null,
      b && !b.takeover_active ? h('button.ngo-btn', { onclick: () => guard(store.api.browserTakeoverBegin(b.id).then(() => browserPanel(box, store, seatId)), '已接管，请直接在原浏览器标签页操作') }, '人工接管') : null,
      b && b.takeover_active ? h('button.ngo-btn.primary', { onclick: () => guard(store.api.browserTakeoverEnd(b.id).then(() => browserPanel(box, store, seatId)), '已交回') }, '交回托管') : null,
      inst ? h('button.ngo-btn.danger', { onclick: () => guard(store.api.browserTakeoverAbandon(inst.id).then(() => browserPanel(box, store, seatId)), '已放弃接管') }, '放弃接管') : null),
    frameImg);
}

/** The seat's own branch: what it holds, its diff, and a merge back into the main workspace. */
async function worktreePanel(box, store, ui, id) {
  let st;
  try { st = await store.api.worktreeStatus(id); }
  catch (e) { fill(box, h('div.wt-line.bad', `读取分支状态失败：${e.message}`), h('div.ops-row', h('button.ngo-btn', { onclick: () => worktreePanel(box, store, ui, id) }, '重试'))); return; }
  if (!box.isConnected) return;
  const hasAhead = Number(st.ahead || 0) > 0;
  const hasUncommitted = (st.uncommitted || []).length > 0;
  const pending = (!!st.patch || hasAhead || hasUncommitted) && !st.merged;
  const state = !st.dir ? '分支尚未创建（第一回合开始时创建）'
    : st.merged ? '已全部合并回主工作区'
      : hasAhead && !hasUncommitted && !st.patch ? '有待合并的提交'
        : pending ? '有待合并的改动'
          : '与主线一致，没有改动';
  const merge = async () => {
    try {
      const r = await store.api.worktreeMerge(id);
      toast(r?.merged ? `✓ 已合并 ${r.files_changed ?? 0} 个文件回主工作区` : '没有需要合并的改动', r?.merged ? 'ok' : 'warn', 4000);
    } catch (e) {
      toast(e.status === 409 ? (/busy/.test(e.message) ? '正在运行或主工作区被占用：等回合结束后再合并' : `暂时不能合并：${e.message}`) : `合并失败：${e.message}`, 'bad', 7000);
    }
    worktreePanel(box, store, ui, id);
  };
  fill(box,
    h('div.wt-state', h(`span.wt-dot${pending ? '.pending' : ''}`), h('span', state)),
    kv([['分支', st.branch || '—'], ['目录', st.dir || '—'], ['未提交改动', (st.uncommitted || []).length ? `${st.uncommitted.length} 个文件` : '无'], ['领先主线', `${st.ahead || 0} 个提交`]]),
    st.diff_stat ? h('pre.wt-stat', st.diff_stat) : null,
    h('div.ops-row',
      h('button.ngo-btn', { disabled: !st.patch, onclick: () => ui.inspectDiff?.(`${store.label(id)} › 独立分支 › diff`, st.patch) }, icon('search', 16), '查看分支 Diff'),
      h('button.ngo-btn.primary', { disabled: store.archived || !pending, onclick: merge }, icon('download', 16), '合并回主工作区'),
      h('button.ngo-btn', { onclick: () => worktreePanel(box, store, ui, id) }, icon('refresh', 16), '刷新')));
}

/** Delete safely: a seat whose branch still holds unmerged work asks once more before that work is dropped. */
async function deleteSeatFlow(store, ui, id, win) {
  try {
    await store.api.deleteSeat(id, { safe: true });
    win?.close();
    toast(`✓ 已删除席位 ${id}`, 'ok');
  } catch (e) {
    if (e.status === 409 && /worktree|unmerged/i.test(e.message)) { forceDeleteDialog(store, ui, id, win); return; }
    if (e.status === 409) throw new Error('席位正在运行：先停止它的回合再删除');
    throw e;
  }
}
function forceDeleteDialog(store, ui, id, win) {
  const body = h('div.dlg',
    h('div.dlg-ico', icon('warning', 16), h('span.dlg-q', `「${store.label(id)}」的独立分支里还有没合并的改动`)),
    h('div.dlg-text', '直接删除会连同这个分支一起丢弃这些改动。可以先合并回主工作区，或确认丢弃。'),
    h('div.dlg-btns',
      h('button.ngo-btn', { onclick: () => dw.close() }, '取消'),
      h('button.ngo-btn', { onclick: async () => {
        dw.close();
        try { const r = await store.api.worktreeMerge(id); toast(r?.merged ? `✓ 已合并 ${r.files_changed ?? 0} 个文件，可以放心删除了` : '没有需要合并的改动', 'ok', 4000); }
        catch (e) { toast(`合并失败：${e.message}`, 'bad', 7000); }
      } }, icon('download', 16), '先合并回主工作区'),
      h('button.ngo-btn.danger-solid', { onclick: async () => {
        dw.close();
        try { await store.api.deleteSeat(id, { safe: true, force: true }); win?.close(); toast(`✓ 已删除席位 ${id}，并丢弃了它的分支`, 'ok'); }
        catch (e) { toast(`删除失败：${e.message}`, 'bad'); }
      } }, '仍要强制删除并丢弃分支')));
  const dw = openWindow({ id: 'seat-force-delete', title: '删除席位', icon: 'warning', body, fit: true, minW: 420, maxW: 560, maxH: 320, at: 'center', dialog: true });
}

/* ================================================================ 接力时间线（泳道） */
function openRelayWin(store, ui, origin) {
  const body = h('div.relay-win');
  const topo = document.getElementById('topo')?.getBoundingClientRect();
  const w = openWindow({ id: 'relay', title: '时间线', icon: 'clock', body, origin, fit: true, minW: 420, maxW: window.innerWidth - (topo ? topo.left : 0) - 16, maxH: window.innerHeight - 56, flush: true, at: 'work' });
  const paint = () => {
    if (!document.body.contains(body)) return;
    const keep = body.querySelector('.rl-scroll')?.scrollTop;
    fill(body, relaySvg(store, ui));
    if (keep != null) body.querySelector('.rl-scroll').scrollTop = keep;
  };
  paint();
  w.own(store.on('state', paint));
  return w;
}
/** Swim lanes, time downwards. Work handed over / answers returned are pixel right-angle lines (across → down →
 *  across) ending in an arrowhead; a new lease is a break in the lane; a step is a diamond (click = review it).
 *  Hovering a line lights up the two turns it joins. */
function relaySvg(store, ui) {
  const turns = (store.state?.turns || []).slice().sort((a, b) => turnNum(a.id) - turnNum(b.id));
  const order = [HUMAN, store.root, ...((ui.topo?.order || []).map((x) => x.id))].filter((x, i, a) => x && a.indexOf(x) === i);
  for (const s of store.seats) if (!order.includes(s.id)) order.push(s.id);
  const LW = 92, X0 = 18, Y0 = 18, GAP = 30, TIGHT = 12;
  const byseq = new Map(store.entries.map((e) => [e.seq, e]));
  // ordinal time: trigger entries, turn starts / ends, steps — compressed into slots
  const evs = [];
  for (const t of turns) {
    const trig = byseq.get(t.trigger);
    if (trig && trig.from !== t.seat) evs.push({ ts: tsMs(trig.ts) ?? tsMs(t.started) ?? 0, k: 'q', t });
    evs.push({ ts: tsMs(t.started) ?? 0, k: 's', t });
    evs.push({ ts: tsMs(t.ended) ?? Date.now(), k: 'e', t });
  }
  for (const s of store.steps) if (s.seat && !s.baseline) evs.push({ ts: tsMs(s.ts) ?? 0, k: 'p', s });
  const rank = { q: 0, s: 1, p: 2, e: 3 };
  evs.sort((a, b) => a.ts - b.ts || rank[a.k] - rank[b.k]);
  const slot = new Map();
  let y = Y0, last = null;
  for (const e of evs) { if (last != null) y += e.ts - last > 400 ? GAP : TIGHT; slot.set(e, y); last = e.ts; }
  const yOf = (pred) => { const e = evs.find(pred); return e ? slot.get(e) : null; };
  const H = y + 40, Wd = X0 * 2 + order.length * LW;
  const laneX = (id) => Math.round(X0 + order.indexOf(id) * LW + LW / 2);
  const ink = cssVar('--ngo-ink-purple');
  const g = h('svg', { width: Wd, height: H, viewBox: `0 0 ${Wd} ${H}`, 'shape-rendering': 'crispEdges', class: 'relay-svg' });
  const gl = h('g'), gb = h('g'), gl2 = h('g');
  for (const id of order) g.append(h('rect', { x: laneX(id) - 1, y: 0, width: 2, height: H, fill: cssVar('--ngo-line-soft') }));
  g.append(gl, gb, gl2);
  const P = (pts) => 'M' + pts.map(([a, b]) => `${Math.round(a)},${Math.round(b)}`).join(' L');
  const head = (x, yy, dir, col) => h('polygon', { points: (dir > 0 ? [[x, yy], [x - 7, yy - 5], [x - 7, yy + 5]] : [[x, yy], [x + 7, yy - 5], [x + 7, yy + 5]]).map((p) => p.join(',')).join(' '), fill: col });
  const bars = new Map();
  // turn bars
  for (const t of turns) {
    if (!order.includes(t.seat)) continue;
    const x = laneX(t.seat);
    const y1 = yOf((e) => e.k === 's' && e.t === t), y2 = yOf((e) => e.k === 'e' && e.t === t);
    if (y1 == null) continue;
    const bar = h('rect', { x: x - 6, y: y1, width: 12, height: Math.max(8, (y2 ?? y1 + 8) - y1), fill: seatHex(t.seat), stroke: ink, 'stroke-width': 2, class: 'rl-turn' + (t.status === 'running' ? ' running' : '') + (t.status === 'queued' ? ' queued' : '') });
    bar.addEventListener('click', () => ui.inspectTurn(t.id, 'prompt'));
    tip(bar, () => kv([['turn', t.id], ['seat', t.seat], ['status', t.status], ['trigger_from', t.trigger_from], ['started', fmtTime(t.started)], ['ended', fmtTime(t.ended)]]));
    gb.append(bar);
    bars.set(t.id, bar);
  }
  // a right-angle link with an arrowhead, lighting up the two turns it joins on hover
  const link = (pts, col, ends, { dash = null, held = false } = {}) => {
    const grp = h('g', { class: 'rl-link' });
    grp.append(h('path', { d: P(pts), fill: 'none', stroke: 'transparent', 'stroke-width': 10, class: 'rl-hit' }),
      h('path', { d: P(pts), fill: 'none', stroke: col, 'stroke-width': 2, 'stroke-linecap': 'square', ...(dash ? { 'stroke-dasharray': dash } : {}) }));
    const [ax, ay] = pts[pts.length - 1], [bx] = pts[pts.length - 2];
    grp.append(head(ax, ay, ax > bx ? 1 : -1, col));
    if (held) { const [mx, my] = pts[1]; grp.append(h('rect', { x: mx - 5, y: my - 5, width: 10, height: 10, fill: col, stroke: ink, 'stroke-width': 2 })); }
    grp.addEventListener('mouseenter', () => { grp.classList.add('hl'); for (const id of ends) bars.get(id)?.classList.add('hl'); });
    grp.addEventListener('mouseleave', () => { grp.classList.remove('hl'); for (const id of ends) bars.get(id)?.classList.remove('hl'); });
    return grp;
  };
  const route = (fx, fy, tx, ty) => { const mx = Math.round((fx + tx) / 2); return [[fx, fy], [mx, fy], [mx, ty], [tx, ty]]; };
  for (const t of turns) {
    if (!order.includes(t.seat)) continue;
    const x = laneX(t.seat);
    const y1 = yOf((e) => e.k === 's' && e.t === t), y2 = yOf((e) => e.k === 'e' && e.t === t);
    if (y1 == null) continue;
    const from = t.trigger_from || HUMAN;
    if (from !== t.seat && order.includes(from) && !t.relay) {
      const fx = laneX(from);
      const fy = yOf((e) => e.k === 'q' && e.t === t) ?? y1;
      const dir = x > fx ? 1 : -1;
      const parent = t.parent_turn && bars.has(t.parent_turn) ? t.parent_turn : null;
      gl.append(link(route(fx + dir * 7, fy, x - dir * 8, y1 + 4), seatHex(from), [t.id, parent].filter(Boolean)));
    }
    if (y2 != null && t.reply_seq != null) {
      const held = (t.signals || []).some((x2) => /relay_held|relay_paused/.test(String(x2)));
      for (const to of t.reply_to || [from]) {
        if (to === t.seat || !order.includes(to)) continue;
        const relayTurn = turns.find((r) => r.seat === to && r.trigger === t.reply_seq);
        const ty = relayTurn ? yOf((e) => e.k === 's' && e.t === relayTurn) ?? y2 + 10 : y2 + 10;
        const tx = laneX(to), dir = tx > x ? 1 : -1;
        gl2.append(link(route(x + dir * 7, y2, tx - dir * 8, ty), seatHex(t.seat), [t.id, relayTurn?.id].filter(Boolean), { dash: held ? '4 3' : null, held }));
      }
    }
  }
  // leases: a break in the lane where a new lease began
  for (const id of order) {
    const s = store.seat(id); if (!s) continue;
    const ls = [...(s.past_leases || []), ...(s.lease?.handle ? [s.lease] : [])];
    ls.forEach((l, i) => {
      if (!i) return;
      const ly = yOf((e) => e.k === 's' && e.t.seat === id && (tsMs(e.t.started) ?? 0) >= (tsMs(l.born) ?? 0) - 1500);
      if (ly == null) return;
      const x = laneX(id);
      const brk = h('g', { class: 'rl-break' }, h('rect', { x: x - 14, y: ly - 11, width: 28, height: 6, fill: cssVar('--ngo-body') }), h('rect', { x: x - 14, y: ly - 12, width: 28, height: 2, fill: ink }), h('rect', { x: x - 14, y: ly - 6, width: 28, height: 2, fill: ink }));
      tip(brk, () => kv([['reason', ls[i - 1].reason || '—'], ['handle', String(l.handle || '').slice(0, 12) + '…']], '换班'));
      g.append(brk);
    });
  }
  for (const e of evs) {
    if (e.k !== 'p' || !order.includes(e.s.seat)) continue;
    const x = laneX(e.s.seat) + 14; const yy = slot.get(e);
    const d = h('polygon', { points: `${x},${yy - 6} ${x + 6},${yy} ${x},${yy + 6} ${x - 6},${yy}`, fill: cssVar('--ngo-paper'), stroke: seatHex(e.s.seat), 'stroke-width': 2, class: 'rl-step' });
    d.addEventListener('click', () => ui.stage.review(e.s.n));
    tip(d, () => kv([['step', e.s.n], ['label', e.s.label], ...(e.s.files || []).slice(0, 4).map((f) => [f.change, basename(f.path)])]));
    g.append(d);
  }
  const headRow = h('div.rl-head', { style: { width: Wd + 'px' } }, order.map((id) => h('div.rl-lane-h', { style: { left: laneX(id) - LW / 2 + 'px', width: LW + 'px' } }, avatar(id, store.label(id), { size: 22 }), h('span', store.label(id)))));
  return h('div.rl-scroll', headRow, g);
}

/* ================================================================ 会话柜 */
function openSessionsWin(store, ui, origin) {
  const body = h('div.cab', winLoading('正在读取会话列表…'));
  const w = openWindow({ id: 'sessions', title: '会话', icon: 'folderopen', body, origin, fit: true, minW: 760, maxW: Math.min(1040, window.innerWidth - Math.round(window.innerWidth * 0.22) - 24), maxH: window.innerHeight - 90, at: 'work', flush: true });
  let paintId = 0, paintDeferred = false;
  const getApi = () => store.api || new Api(null);
  async function paint(tries = 0) {
    if (!body.isConnected) return;
    const id = ++paintId;
    const api = getApi();
    let hi = store._hubInfo, driveBtn;
    const hubPath = () => hi?.hub || api.hub || '';
    const paintDrive = () => {
      const freeStr = hi?.free_bytes != null ? `余 ${fmtBytes(hi.free_bytes)}` : '';
      const usedFrac = hi?.total_bytes ? Math.max(0, Math.min(1, 1 - (hi.free_bytes || 0) / hi.total_bytes)) : null;
      fill(driveBtn, pxImg('/ui/img/database.png', 16),
        h('span.hc-path', hubPath() || '数据仓'),
        usedFrac != null ? h('span.ngo-progress.hc-bar', h('i', { style: { width: Math.round((1 - usedFrac) * 100) + '%', background: 'var(--ngo-ok)' } })) : null,
        freeStr ? h('span.hc-free', freeStr) : null,
        h('span.hc-act', '换盘…'));
    };
    api.hubInfo({ drives: false }).catch(() => null).then((info) => {
      if (id !== paintId || !body.isConnected) return;
      if (!info) return;
      hi = store._hubInfo = info;
      if (driveBtn) paintDrive();
    });
    let list;
    try { list = await api.sessions(); }
    catch {
      if (id !== paintId || !body.isConnected) return;
      if (tries < 6) setTimeout(() => {
        if (id !== paintId || !body.isConnected) return;
        paint(tries + 1);
      }, 400);
      return;
    }
    if (id !== paintId || !body.isConnected) return;
    if (body.querySelector('.nick-in')) { paintDeferred = true; return; }
    paintDeferred = false;
    const active = list.filter((s) => s.status !== 'archived');
    const arch = list.filter((s) => s.status === 'archived');
    const lifecycle = !list.length || list.some((s) => 'status' in s);
    const thumbs = new Map();
    driveBtn = h('button.ngo-btn.hub-chip', { onclick: () => toggleWindow('hub', () => openHubWin(store, ui, driveBtn, { onChanged: paint })) });
    paintDrive();
    tip(driveBtn, () => kv([['hub', hubPath() || '—'], ['source', hi?.source || '—'], hi?.free_bytes != null ? ['可用空间', fmtBytes(hi.free_bytes)] : null, hi?.total_bytes != null ? ['总容量', fmtBytes(hi.total_bytes)] : null], '存储位置'));
    const topBar = h('div.cab-bar',
      h('button.ngo-btn.primary', { onclick: () => toggleWindow('newsession', () => openNewSessionWin(store, ui, topBar)) }, h('span.plus'), '新建会话'),
      h('button.ngo-btn', { onclick: () => toggleWindow('kit', () => openKitWin(store, ui, topBar, { name: 'lead.md' }), (w) => w._kitName === 'lead.md') }, icon('notebook', 16), '配置'),
      h('button.ngo-btn', { onclick: () => toggleWindow('providers', () => openProvidersWin(store, ui, topBar)) }, icon('lock', 16), 'API 密钥'),
      store.state ? h('button.ngo-btn', { onclick: () => toggleWindow('approvals', () => openOpsOverviewWin(store, ui, topBar)) }, icon('bell', 16), '调度') : null,
      h('span.grow'),
      driveBtn);
    const card = (s) => {
      const thumb = h('div.mini-topo');
      thumbs.set(s.id, thumb);
      const cur = s.id === store.sid;
      const titleEl = h('div.cc-title', s.title || s.id);
      const nickname = inlineNickname(titleEl, async (title) => {
        try {
          await api.patchSession({ title }, s.id);
          titleEl.textContent = title;
          paint();
          if (cur) await store.refreshState?.();
        } catch (e) { toast(e.message, 'bad'); }
      }, () => { if (paintDeferred) paint(); });
      const c = h(`div.cab-card.active${cur ? '.current' : '.openable'}`, { dataset: { sid: s.id }, onclick: cur ? null : (e) => openCard(e, s) },
        thumb, h('div.nick-row', nickname),
        h('div.cc-glyphs', h('span.cc-seats', Array.from({ length: Math.min(s.seats || 0, 8) }, () => h('i'))), s.running ? h('span.typing', h('i'), h('i'), h('i')) : null, s.open_asks ? h('span.bang.sm', '!') : null),
        h('div.cc-actions',
          h('button.ngo-btn.archive-btn', { disabled: !lifecycle, onclick: () => archive(s) }, h('img', { src: '/ui/img/installer.png', width: 16, height: 16, alt: '' }), '归档')));
      tip(c.querySelector('.cc-title'), () => kv([['id', s.id], ['cwd', s.cwd], ['created', fmtTime(s.created)], ['last_ts', fmtTime(s.last_ts)], ['seats', s.seats ?? '—'], ['running', s.running ?? '—'], ['open_asks', s.open_asks ?? '—'], ['steps', s.steps ?? '—']]));
      return c;
    };
    const archCard = (s) => {
      const cur = s.id === store.sid;
      const c = h(`div.cab-card.drawer${cur ? '.current' : '.openable'}`, { dataset: { sid: s.id }, onclick: cur ? null : (e) => openCard(e, s) },
        h('img.drawer-ico', { src: '/ui/img/installer.png', width: 32, height: 32, alt: '' }), h('div.cc-title', s.title || s.id),
        h('div.cc-actions', h('button.ngo-btn', { onclick: () => guard(api.unarchive(s.id).then(() => { paint(); if (s.id === store.sid) store.refreshState?.(); }), '↥') }, icon('upload', 16), '取出'),
          h('button.ngo-btn.del-btn', { disabled: !lifecycle, onclick: () => toggleWindow('destroy', () => destroyDialog(store, api, s, paint), (w) => w._sessionId === s.id) }, h('span.dz-x'), '删除')));
      tip(c.querySelector('.cc-title'), () => kv([['id', s.id], ['archived_at', fmtTime(s.archived_at)], ['steps', s.steps ?? '—']]));
      return c;
    };
    fill(body, topBar, h('div.cab-grid',
      h('div.cab-zone.live-zone', h('div.zone-h', h('img', { src: '/ui/img/folderopen.png', width: 64, height: 64, alt: '' }), h('span', '进行中')), h('div.cab-cards', active.length ? active.map(card) : h('div.drawer-empty'))),
      h('div.cab-zone.arch-zone', h('div.zone-h.cold', h('img', { src: '/ui/img/installer.png', width: 64, height: 64, alt: '' }), h('span', '已归档')), h('div.cab-cards', arch.length ? arch.map(archCard) : h('div.drawer-empty')))));
    // Parallel mini topology thumbnails (max concurrency 4 + stale paint guard)
    for (let i = 0; i < active.length; i += 4) {
      if (id !== paintId || !body.isConnected) return;
      await Promise.all(active.slice(i, i + 4).map(async (s) => {
        const el = thumbs.get(s.id);
        const tp = s.id === store.sid ? store.topology : await api.topology(s.id).catch(() => null);
        if (id !== paintId || !body.isConnected) return;
        if (tp && el) fill(el, miniTopo(tp));
      }));
    }
  }
  function openCard(e, s) {
    if (e.target.closest('button, input, a')) return;
    if (store.switchSession) {
      w.close();
      store.switchSession(s.id);
      return;
    }
    location.search = `?session=${encodeURIComponent(s.id)}`;
  }
  async function archive(s) {
    const api = getApi();
    try { await api.archive(s.id); toast('▣ ' + (s.title || s.id), 'ok', 2000); }
    catch (e) {
      if (e.status === 409) { stopThenArchive(s); return; }
      toast(e.message, 'bad'); return;
    }
    if (s.id === store.sid) await store.refreshState?.();
    paint();
  }
  function stopThenArchive(s) {
    const api = getApi();
    const body2 = h('div.dlg', h('div.dlg-ico', h('img', { src: '/ui/img/installer.png', width: 64, height: 64, alt: '' }), h('span.typing', h('i'), h('i'), h('i'))),
      h('div.dlg-q', '还有回合在跑，先停再归档？'),
      h('div.dlg-btns', h('button.ngo-btn', { onclick: () => dw.close() }, '取消'), h('button.ngo-btn.primary', { onclick: async () => { dw.close(); await guard(api.archive(s.id, true), '▣'); if (s.id === store.sid) await store.refreshState?.(); paint(); } }, icon('pause', 16), '先停掉再归档')));
    const dw = openWindow({ id: 'archive-stop', title: '归档', icon: 'installer', body: body2, fit: true, maxW: 440, maxH: 300, at: 'center', dialog: true });
  }
  paint();
  return w;
}
function miniTopo(tp) {
  const W = 140, H = 56;
  const g = h('svg', { width: W, height: H, viewBox: `0 0 ${W} ${H}`, 'shape-rendering': 'crispEdges' });
  const ink = cssVar('--ngo-ink-purple');
  const seats = tp.seats || [];
  const root = tp.root;
  const kids = seats.filter((s) => s.id !== root);
  g.append(h('rect', { x: 4, y: 4, width: 12, height: 12, fill: seatHex(root || '?'), stroke: ink, 'stroke-width': 2 }));
  if (kids.length) g.append(h('rect', { x: 9, y: 16, width: 2, height: Math.min(H - 10, 16 + kids.length * 9) - 16 + 2, fill: ink }));
  kids.slice(0, 5).forEach((s, i) => {
    const y = 20 + i * 8;
    const dx = s.forked_from ? 26 : 18;
    g.append(h('rect', { x: 10, y, width: dx - 10, height: 2, fill: ink }), h('rect', { x: dx, y: y - 3, width: 40, height: 7, fill: seatHex(s.id), stroke: ink, 'stroke-width': 1 }));
    if (s.status === 'running') g.append(h('rect', { x: dx + 44, y: y - 2, width: 4, height: 4, fill: ink }));
  });
  (tp.artifacts || []).slice(0, 4).forEach((a, i) => g.append(h('rect', { x: W - 20, y: 6 + i * 12, width: 12, height: 9, fill: cssVar('--ngo-paper'), stroke: ink, 'stroke-width': 2 })));
  return g;
}
async function destroyDialog(store, api, s, after) {
  const [tp, steps] = await Promise.all([s.id === store.sid ? store.topology : api.topology(s.id).catch(() => null), api.steps(s.id).catch(() => [])]);
  const seen = new Set(); let bytes = 0;
  for (const st of steps) for (const f of st.files || []) if (f.sha && !seen.has(f.sha)) { seen.add(f.sha); bytes += f.size || 0; }
  const seats = tp?.seats || [];
  const name = s.title || s.id;
  const inp = h('input.ngo-input.dd-in', { spellcheck: false });
  const go = h('button.ngo-btn.danger-solid', { disabled: true }, h('img', { src: '/ui/img/binfull.png', width: 16, height: 16, alt: '' }), '删除会话');
  inp.addEventListener('input', () => { go.disabled = inp.value.trim() !== name; });
  const sizeCells = Math.max(1, Math.min(24, Math.ceil(Math.log2(Math.max(2, bytes / 1024)))));
  const body = h('div.dd',
    h('div.ngo-alert-title', '删除会话'),
    h('div.dd-name', name),
    h('div.dd-what',
      h('div.dd-row', h('span.dd-k', h('img', { src: '/ui/img/user.png', width: 32, height: 32, alt: '' })), h('span.dd-v', seats.map((x) => avatar(x.id, x.label, { size: 22 })))),
      h('div.dd-row', h('span.dd-k', h('img', { src: '/ui/img/calendar.png', width: 32, height: 32, alt: '' })), h('span.dd-v.dd-steps', steps.slice(0, 60).map((st) => h('i', { style: st.seat ? { background: seatColor(st.seat) } : {} })))),
      h('div.dd-row', h('span.dd-k', h('img', { src: '/ui/img/drivelocked.png', width: 32, height: 32, alt: '' })), h('span.dd-v.dd-size', Array.from({ length: sizeCells }, () => h('i'))))),
    h('div.dd-type', h('img', { src: '/ui/img/edit.png', width: 32, height: 32, alt: '' }), inp),
    h('div.dlg-btns', h('button.ngo-btn', { onclick: () => dw.close() }, '取消'), go));
  tip(body.querySelector('.dd-steps'), () => kv([['steps', steps.length]]));
  tip(body.querySelector('.dd-size'), () => kv([['bytes', fmtBytes(bytes)], ['blobs', seen.size]]));
  go.onclick = async () => {
    go.disabled = true;
    try { await api.destroy(s.id); dw.close(); toast('✕ ' + name, 'ok'); if (s.id === store.sid) location.search = ''; else after(); }
    catch (e) { toast(e.message, 'bad'); go.disabled = false; }
  };
  const dw = openWindow({ id: 'destroy', title: '删除会话', icon: 'warning', body, fit: true, minW: 480, maxW: 540, maxH: 520, at: 'center', dialog: true, cls: 'danger-win', meta: { _sessionId: s.id } });
  setTimeout(() => inp.focus(), 50);
  return dw;
}

/* ================================================================ 共识与决策 */
function openPinsAndLedgerWin(store, ui, origin, opts, name) {
  const body = h('div');
  const w = openWindow({ id: 'pins', title: '共识', icon: 'bookmark', cls: 'note-win', noClose: true, body, origin, fit: true, minW: 360, maxW: 520, maxH: window.innerHeight - 90, at: origin ? 'below-right' : 'work' });
  const { pins = [], worklog = [] } = store.state || {};
  let curTab = opts.tab ?? (name === 'ledger' || opts.seq != null || opts.seat != null || (!pins.length && worklog.length) ? 'ledger' : 'pins');
  const F = { seat: opts.seat ?? null, word: null };

  // names, sections, filters and buttons all come from the `words` policy and the kernel's transitions (words.js)
  const markWith = (seq) => async (o, b) => {
    if (b.disabled) return;
    b.disabled = true;
    try { await guard(store.api.mark({ re: seq, op: o.op, ...(o.run ? { run: true } : {}) })); }
    finally { if (b.isConnected) b.disabled = store.archived; }
  };
  function pinsPane(pins) {
    const row = (p) => h(`div.pin-row.s-${p.state}`, h(`div.sticky.s-${p.state}${p.state === 'proposed' ? '.proposed' : ''}${p.state === 'removed' ? '.removed' : ''}`, h('span.st-text', p.text)),
      h('div.pin-acts',
        opsFor(store, 'pin', p.state).map((o) => opKey(o, markWith(p.seq), { disabled: store.archived })),
        h('button.ngo-btn.text', { onclick: () => ui.inspectJSON(`共识 › #${p.seq}`, p) }, '#' + p.seq)));
    const sections = stateGroups(store, 'pin').flatMap(([word, states]) => {
      const rows = pins.filter((p) => states.includes(p.state));
      return rows.length ? [sec(word, rows.map(row))] : [];
    });
    return h('div.pin-cols', sections.length ? sections : h('div.w-empty'));
  }

  function ledgerPane(all) {
    const seats = [...new Set(all.map((x) => x.from))];
    const groups = stateGroups(store, 'worklog');
    const inGroup = (x) => !F.word || (groups.find(([w]) => w === F.word)?.[1] || []).includes(x.state);
    const rows = all.filter((x) => (!F.seat || x.from === F.seat) && inGroup(x)).slice().reverse();
    const plain = plainWord(store, 'worklog');
    return [
      h('div.ngo-toolbar.ledger-bar',
        h('div.ngo-seg', h('button', { 'aria-checked': String(!F.seat), onclick: () => { F.seat = null; paint(); } }, '全部'), seats.map((s) => h('button', { 'aria-checked': String(F.seat === s), onclick: () => { F.seat = s; paint(); } }, h('i.dot', { style: { background: seatColor(s) } }), store.label(s)))),
        h('div.ngo-seg', groups.map(([word]) => h('button', { 'aria-checked': String(F.word === word), onclick: () => { F.word = F.word === word ? null : word; paint(); } }, word)))),
      h('div.ledger-rows', rows.map((x) => {
        const word = stateWord(store, 'worklog', x.state);
        return h(`div.lg-row.s-${x.state}${opts.seq === x.seq ? '.flash' : ''}`, { style: { '--seat': seatColor(x.from) } },
          h('span.b-bar'), h('div.lg-text', x.text),
          h('div.lg-acts',
            word !== plain ? h(`span.lg-st.s-${x.state}`, word) : null,
            opsFor(store, 'worklog', x.state).map((o) => opKey(o, markWith(x.seq), { disabled: store.archived })),
            h('button.ngo-btn.text', { onclick: () => ui.inspectJSON(`决策 › #${x.seq}`, x) }, '#' + x.seq)));
      })),
    ];
  }
  function paint() {
    if (!body.isConnected) return;
    const prevScroll = (body.querySelector('.ledger-rows') || body.querySelector('.pin-cols') || w.bodyEl)?.scrollTop ?? 0;
    const winScroll = w.bodyEl?.scrollTop ?? 0;
    const { pins = [], worklog = [] } = store.state || {};
    const pinCount = pins.filter((p) => p.state === 'active' || p.state === 'proposed').length;
    const labels = [['pins', pinCount ? `共识 (${pinCount})` : '共识'], ['ledger', worklog.length ? `决策 (${worklog.length})` : '决策']];
    w._pinsTab = curTab;
    body.className = curTab === 'ledger' ? 'ledger' : 'pins-win';
    const pane = curTab === 'ledger' ? ledgerPane(worklog) : [pinsPane(pins)];
    const head = h('div.note-head', tabs(labels, curTab, (tab) => { curTab = tab; paint(); }), curTab === 'ledger' ? pane[0] : null);
    fill(body, head, curTab === 'ledger' ? pane[1] : pane[0]);
    const listBox = body.querySelector('.ledger-rows') || body.querySelector('.pin-cols');
    if (listBox) listBox.scrollTop = prevScroll;
    if (w.bodyEl) w.bodyEl.scrollTop = winScroll;
  }
  paint();
  if (opts.seq != null) body.querySelector('.lg-row.flash')?.scrollIntoView({ block: 'nearest' });
  w.own(store.on('state', paint));
  return w;
}

/* ================================================================ 步骤详情 */
function openStepWin(store, ui, origin, opts = {}) {
  const s = store.steps.find((x) => x.n === opts.n);
  if (!s) return null;
  const body = h('div.step-win',
    h('div.sw-head', s.seat ? avatar(s.seat, store.label(s.seat), { size: 32 }) : h('span.av.ghost'), h('div.sw-id', h('div.sw-name', `#${s.n} · ${s.label || ''}`), h('div.sw-param', `${s.cause || ''} · ${fmtTime(s.ts)}${s.turn ? ' · ' + s.turn : ''}`))),
    h('div.files', (s.files || []).map((f) => h(`div.f-row.c-${f.change}`, h('span.f-ch', f.change), h('button.ngo-btn.text.f-path', { onclick: () => ui.stage.open(f.path, { step: s.n }) }, f.path), h('span.f-size', fmtBytes(f.size))))),
    h('div.dlg-btns', s.turn ? h('button.ngo-btn', { onclick: () => ui.inspectTurn(s.turn, 'diff') }, '查看 Diff') : null,
      confirmBtn('回退到这一步', 'danger', () => store.api.restore(s.n).then(() => toast(`↶ #${s.n}`, 'ok')), '再点一次确认回退')));
  return openWindow({ id: 'step', title: `#${s.n}`, icon: 'calendar', body, origin, fit: true, minW: 420, maxW: 620, maxH: 520, meta: { _stepN: s.n } });
}

/* ================================================================ 席位表单 */
/** A seat id suggestion from a model id: its last word that is not a version number or an effort name. */
function suggestSeatId(store, ad, model, taken) {
  const efforts = new Set(effortsOf(ad, model).map((x) => String(x).toLowerCase()));
  const words = String(model || '').toLowerCase().split(/[^a-z0-9]+/).filter((w) => /^[a-z][a-z0-9]*$/.test(w) && !efforts.has(w));
  const base = (words[words.length - 1] || 'agent').slice(0, 30);
  if (!taken.has(base)) return base;
  for (let i = 2; i < 100; i++) if (!taken.has(`${base}-${i}`)) return `${base}-${i}`;
  return `${base}-${Date.now() % 10000}`;
}
const linesOf = (v) => String(v || '').split(/\r?\n/).map((x) => x.trim()).filter(Boolean);

function openSeatForm(store, ui, origin, opts = {}) {
  const s = opts.id ? store.seat(opts.id) : null;
  let ads = store.adapters || {};
  const taken = new Set(store.seats.map((x) => x.id));
  let idTouched = false, labelTouched = !!s?.custom_label;
  const idIn = s ? null : h('input.ngo-input', { spellcheck: false, placeholder: '字母 / 数字 / - / _，例如 sol-2' });
  const labelIn = h('input.ngo-input', { value: s?.label || '', spellcheck: false, placeholder: '在拓扑和对话里显示的名字' });
  const parentSel = h('select.ngo-select', { disabled: !!s },
    h('option', { value: '' }, '直属主控（默认）'),
    store.seats.filter((x) => x.id !== s?.id).map((x) => h('option', { value: x.id, selected: (s?.parent_seat ?? '') === x.id }, `${x.label || x.id}（${x.id}）`)));
  if (idIn) idIn.addEventListener('input', () => { idTouched = true; });
  labelIn.addEventListener('input', () => { labelTouched = true; });

  // 权限: one card per access profile the chosen harness offers (its access_meta words when it has them)
  let acc = s?.access || null;
  const accBox = h('div.acc-cards', { role: 'radiogroup' });
  const paintAccess = () => {
    const ad = ads[picker.value.harness] || {};
    const list = accessOf(ad);
    if (!list.some((a) => a.key === acc)) acc = (list.find((a) => a.key === ad.default_access) || list[0] || {}).key || null;
    fill(accBox, list.length ? list.map((a) => h('button.acc-card', { type: 'button', role: 'radio', 'aria-checked': String(a.key === acc), dataset: { access: a.key }, onclick: () => { acc = a.key; paintAccess(); } },
      h('span.acc-top', h('b.acc-name', a.label), h('code.acc-key', a.key), h(`span.acc-lock${a.lock === 'shared' ? '.shared' : ''}`, a.lock === 'shared' ? '不占写锁' : '占写锁')),
      a.desc ? h('span.acc-desc', a.desc) : null)) : h('div.mp-empty', '这个厂商没有声明权限档位，按内核默认处理'));
  };
  const suggest = (v) => {
    if (idIn && !idTouched) idIn.value = suggestSeatId(store, ads[v.harness], v.model, taken);
    if (!labelTouched) labelIn.value = modelName(ads, v.harness, v.model) || v.harness || '';
  };
  const pickerSlot = h('div');
  let picker;
  const paintPicker = () => {
    const h0 = s?.harness || Object.keys(ads)[0] || '';
    const m0 = s ? s.model || '' : catalogOf(ads[h0])[0]?.id || '';
    const e0 = s ? s.effort || '' : '';
    picker = createModelPicker({
      adapters: ads, quotas: store.quotas, harness: h0, model: m0, effort: e0,
      onChange: (v) => { paintAccess(); suggest(v); },
      onConfigureApi: (pid, el) => ui.openProviders?.(pid, el || pickerSlot),
      onRefreshModels: async () => {
        const next = await store.refreshAdapters?.(true);
        if (next && Object.keys(next).length) { ads = next; picker?.setAdapters(next); }
        return next;
      },
    });
    fill(pickerSlot, picker.el);
    paintAccess();
    if (!s) suggest(picker.value);
  };
  if (Object.keys(ads).length) paintPicker();
  else fill(pickerSlot, winLoading('正在读取可用模型…'));

  const scope0 = s?.scope || 'addressed';
  const scopeIns = [['addressed', '仅发给我的'], ['all', '全部消息']].map(([k, l]) =>
    h('label.radio-card', h('input', { type: 'radio', name: 'sf-scope', value: k, checked: k === scope0 }), h('span.rc-body', h('b', l))));
  const wtCk = h('input', { type: 'checkbox', checked: !!s?.worktree });
  const cwdIn = h('input.ngo-input.grow', { value: s?.cwd || '', spellcheck: false, placeholder: `默认：会话工作区 ${store.session?.cwd || ''}` });
  const canPick = typeof window.hbShell?.pickDirectory === 'function';
  const pickBtn = canPick ? h('button.ngo-btn', { type: 'button', onclick: async () => {
    const chosen = await window.hbShell.pickDirectory({ title: '选择这个 Agent 的工作目录', defaultPath: cwdIn.value.trim() || store.session?.cwd || undefined });
    if (chosen) cwdIn.value = chosen.replace(/\\/g, '/');
  } }, icon('folderopen', 16), '浏览…') : null;

  // 高级参数: plain lines, folded away by default
  const mountsIn = h('textarea.ngo-textarea', { rows: 2, spellcheck: false, placeholder: '每行一个，例如 kit/lead.md' }, (s?.mounts || []).join('\n'));
  const argsIn = h('textarea.ngo-textarea', { rows: 2, spellcheck: false, placeholder: '每行一个命令行参数' }, (s?.extra_args || []).join('\n'));
  const envIn = h('textarea.ngo-textarea', { rows: 2, spellcheck: false, placeholder: '每行一个 KEY=VALUE' }, Object.entries(s?.env || {}).map(([k, v]) => `${k}=${v}`).join('\n'));
  const dirsIn = h('textarea.ngo-textarea', { rows: 2, spellcheck: false, placeholder: '每行一个额外可访问的目录' }, (s?.add_dirs || []).join('\n'));
  const leaseIn = h('input.ngo-input', { spellcheck: false, value: s?.lease_policy ? JSON.stringify(s.lease_policy) : '', placeholder: '留空 = 默认；例如 {"max_ctx_tokens": 150000}' });
  const adv = h('details.adv-sec', h('summary', '高级参数'),
    h('div.form-grid.fg-top',
      h('label.ngo-label', '挂载档案'), mountsIn, h('label.ngo-label', '额外参数'), argsIn,
      h('label.ngo-label', '环境变量'), envIn, h('label.ngo-label', '附加目录'), dirsIn,
      h('label.ngo-label', '租约策略'), leaseIn));

  const saveBtn = h('button.ngo-btn.primary', { onclick: save, disabled: !picker }, icon('check', 16), s ? '保存修改' : '创建席位');
  const body = h('div.seat-form.wide',
    h('div.sf-sec', h('div.ngo-h', '身份'), h('div.form-grid',
      h('label.ngo-label', '昵称'), labelIn,
      s ? null : h('label.ngo-label', '席位 ID'), idIn,
      h('label.ngo-label', '上级席位'), parentSel)),
    h('div.sf-sec', h('div.ngo-h', '模型'), pickerSlot),
    h('div.sf-sec', h('div.ngo-h', '权限与隔离'),
      h('div.sf-k', '权限模式'), accBox,
      h('div.sf-k', '可见范围'), h('div.radio-cards', scopeIns),
      h('label.check-row', wtCk, h('span', h('b', '独立 Git 分支'))),
      h('div.sf-k', '工作目录'), h('div.ops-row', cwdIn, pickBtn)),
    h('div.sf-sec', adv),
    h('div.dlg-btns', h('button.ngo-btn', { onclick: () => w.close() }, '取消'), saveBtn));

  async function save() {
    const v = picker.value;
    const b = {
      label: labelIn.value.trim() || undefined, custom_label: !!labelTouched, harness: v.harness, model: v.model || null, effort: v.effort || null,
      scope: body.querySelector('input[name="sf-scope"]:checked')?.value || 'addressed', worktree: !!wtCk.checked,
      mounts: linesOf(mountsIn.value), extra_args: linesOf(argsIn.value), add_dirs: linesOf(dirsIn.value),
    };
    // an untouched name that only mirrored the old model follows the new one (same rule as the chat-head picker)
    if (s && !labelTouched && labelFollowsModel(ads, s)) b.label = modelName(ads, v.harness, v.model) || v.harness;
    if (acc) b.access = acc;
    const cwd = cwdIn.value.trim();
    if (cwd) b.cwd = cwd;
    const env = {};
    for (const l of linesOf(envIn.value)) { const i = l.indexOf('='); if (i <= 0) { toast(`环境变量格式不对：${l}（应为 KEY=VALUE）`, 'bad'); return; } env[l.slice(0, i).trim()] = l.slice(i + 1); }
    b.env = env;
    if (leaseIn.value.trim()) { try { b.lease_policy = JSON.parse(leaseIn.value); } catch { toast('租约策略不是合法的 JSON', 'bad'); return; } }
    else b.lease_policy = null;
    if (!b.harness) { toast('先选一个厂商', 'bad'); return; }
    if (!s) {
      b.id = idIn.value.trim();
      if (!/^[A-Za-z0-9][A-Za-z0-9_-]{0,40}$/.test(b.id)) { toast('席位 ID 只能用字母、数字、- 和 _（以字母或数字开头）', 'bad'); idIn.focus(); return; }
      if (parentSel.value) b.parent_seat = parentSel.value;
    }
    saveBtn.disabled = true;
    try {
      if (s) await store.api.patchSeat(s.id, b); else await store.api.addSeat(b);
      toast(s ? `✓ 已保存 ${b.label || s.id}` : `✓ 已创建席位 ${b.label || b.id}`, 'ok');
      w.close();
    } catch (e) {
      if (e.status === 409) toast(s ? '这个 Agent 正在运行：先停止它的回合，再修改厂商 / 权限 / 工作目录 / 独立分支' : `席位 ID「${b.id}」已存在，换一个`, 'bad', 7000);
      else toast(`保存失败：${e.message}`, 'bad', 7000);
    }
    saveBtn.disabled = false;
  }
  const w = openWindow({ id: 'seatform', title: s ? `编辑席位 · ${s.label || s.id}` : '新建 Agent', icon: 'user', body, origin, fit: true, minW: 560, maxW: 680, maxH: window.innerHeight - 70, at: 'center', meta: { _editId: s?.id || null } });
  w.own(store.on('adapters', () => {
    if (!body.isConnected || !Object.keys(store.adapters || {}).length) return;
    ads = store.adapters;
    if (picker) picker.setAdapters(ads);
    else { paintPicker(); saveBtn.disabled = false; }
  }));
  if (!picker) {
    store.api.adapters().then((next) => {
      if (!body.isConnected) return;
      ads = Object.keys(store.adapters || {}).length ? store.adapters : next;
      if (!Object.keys(ads).length) return;
      store.adapters = ads;
      paintPicker();
      saveBtn.disabled = false;
    });
  }
  return w;
}

/* ================================================================ kit/ 文本 & 数据仓选盘 & 新建会话 */
function openKitWin(store, ui, origin, opts = {}) {
  const api = store?.api || new Api(null);
  const mounted = [...new Set((store?.seats || []).flatMap((s) => (s.mounts || []).filter((m) => /^kit\//.test(m)).map((m) => m.slice(4))))];
  const dlEl = h('datalist', { id: 'dl-kit' }, mounted.map((n) => h('option', { value: n })));
  const nameIn = h('input.ngo-input', { value: opts.name || mounted[0] || '', list: 'dl-kit', spellcheck: false });
  const chips = h('div.ops-row.kit-chips');
  const ta = h('textarea.ngo-textarea.kit-ta', { spellcheck: false });
  // The text in the box belongs to exactly one file: `loaded`. Reads are numbered, and an answer that is no longer
  // the newest request is dropped (a slow read of A can never land under the name B). Saving is possible only
  // while the name in the field is the file the text was read from; a failed read keeps what is shown and keeps
  // saving off until a read succeeds.
  let loaded = null, reqN = 0;
  const saveBtn = h('button.ngo-btn.primary', { disabled: true }, icon('check', 16), '保存');
  const sync = () => {
    const n = nameIn.value.trim();
    saveBtn.disabled = !n || n !== loaded;
    for (const b of chips.querySelectorAll('button')) b.setAttribute('aria-pressed', String(b.dataset.name === loaded));
  };
  const load = async () => {
    const n = nameIn.value.trim();
    if (!n) return;
    w._kitName = n;
    const my = ++reqN;
    saveBtn.disabled = true;
    try {
      const text = await api.kitGet(n);
      if (my !== reqN) return; // a newer read was asked for meanwhile
      ta.value = text; loaded = n;
    } catch (e) {
      if (my !== reqN) return;
      if (e.status === 404) { loaded = n; toast(`${n} 还不存在：保存时会新建`, 'warn', 4000); } // a new file: what is typed here becomes it
      else { loaded = null; toast(`${n} 读取失败：${e.message}（内容未动，重读成功后才能保存）`, 'bad', 7000); }
    }
    sync();
  };
  saveBtn.onclick = async () => {
    const n = nameIn.value.trim();
    if (!n || n !== loaded) { toast('先重读这个文件再保存', 'warn'); sync(); return; }
    await guard(api.kitPut(n, ta.value), '✓ 已保存 ' + n);
  };
  nameIn.addEventListener('input', sync);
  nameIn.addEventListener('keydown', (ev) => { if (ev.key === 'Enter' && !ev.isComposing && ev.keyCode !== 229) { ev.preventDefault(); load(); } });
  api.kitIndex().then((ix) => {
    const all = [...new Set([...(ix?.files || []), ...mounted])];
    fill(dlEl, all.map((n) => h('option', { value: n })));
    fill(chips, all.map((n) => h('button.ngo-btn', { dataset: { name: n }, 'aria-pressed': String(loaded === n), onclick: () => { nameIn.value = n; load(); } }, n)));
    if (!nameIn.value && all[0]) { nameIn.value = all[0]; load(); }
  }).catch(() => {});
  const body = h('div.kit-win', dlEl, chips,
    h('div.ops-row', nameIn, h('button.ngo-btn', { onclick: load }, icon('download', 16), '重读'), h('span.grow'), saveBtn), ta);
  const w = openWindow({ id: 'kit', title: '配置', icon: 'notebook', body, origin, w: 740, h: 640, meta: { _kitName: nameIn.value } });
  if (nameIn.value) load();
  return w;
}

function openHubWin(store, ui, origin, opts = {}) {
  const api = store?.api || new Api(null);
  const body = h('div.hub-win');
  fill(body, winLoading('正在读取磁盘与存储位置…'));
  const w = openWindow({ id: 'hub', title: '存储位置', icon: 'database', body, origin, fit: true, minW: 520, maxW: 640, maxH: 560, at: 'center', dialog: true });
  const canPick = typeof window.hbShell?.pickDirectory === 'function';
  api.hubInfo({ drives: true }).catch(() => null).then((hi) => {
    if (!body.isConnected) return;
    hi = hi || store?._hubInfo || { hub: api.hub || '', drives: [], locked_by_env: false };
    const pathIn = h('input.ngo-input.hub-in', { value: hi.hub || '', spellcheck: false, disabled: !!hi.locked_by_env });
    const migCk = h('input', { type: 'checkbox', checked: true, disabled: !!hi.locked_by_env });
    const pickBtn = canPick ? h('button.ngo-btn', { disabled: !!hi.locked_by_env, onclick: async () => {
      const chosen = await window.hbShell.pickDirectory({ title: '选择数据仓存储目录（所有顶层会话与快照将存于此处）', defaultPath: pathIn.value.trim() || undefined });
      if (chosen) pathIn.value = chosen.replace(/\\/g, '/');
    } }, icon('folderopen', 16), '浏览文件夹…') : null;
    const driveCards = (hi.drives || []).map((d) => {
      const target = d.root.replace(/\/+$/, '') + '/harness_hub';
      const freeFrac = d.total_bytes ? Math.max(0, Math.min(1, (d.free_bytes || 0) / d.total_bytes)) : 0;
      const cur = String(hi.hub || '').toUpperCase().startsWith(d.root.toUpperCase());
      const btn = h(`button.ngo-btn.drive-card${cur ? '.cur' : ''}`, { disabled: !!hi.locked_by_env, onclick: () => { pathIn.value = target; } },
        pxImg('/ui/img/database.png', 32),
        h('div.dc-col', h('div.dc-top', h('b', d.root), h('span.dc-free', `余 ${fmtBytes(d.free_bytes)}`)),
          h('div.ngo-progress.dc-bar', h('i', { style: { width: Math.round(freeFrac * 100) + '%', background: freeFrac < 0.12 ? 'var(--ngo-danger)' : 'var(--ngo-ok)' } }))));
      tip(btn, () => kv([['推荐目录', target], ['可用', fmtBytes(d.free_bytes)], ['总计', fmtBytes(d.total_bytes)]]));
      return btn;
    });
    const save = async () => {
      const next = pathIn.value.trim();
      if (!next) { pathIn.focus(); return; }
      const r = await guard(api.setHub(next, migCk.checked), '✓ 已切换至 ' + next);
      if (!r) return;
      w.close();
      // Everything on this page — its event stream, its session, every list it holds — was read from the old data
      // root (a session of the same id may exist in both). Always start over on the new one, never keep the page.
      const list = await api.sessions().catch(() => []);
      const keep = list.some((s) => s.id === store?.sid) ? store.sid : (list[0]?.id ?? null);
      const url = location.pathname + (keep ? `?session=${encodeURIComponent(keep)}` : '');
      if (url === location.pathname + location.search) location.reload(); else location.assign(url);
    };
    fill(body,
      hi.locked_by_env ? h('div.hub-note.warn', icon('warning', 16), h('span', '环境变量 HARNESS_HUB_DIR 已锁定当前目录')) : null,
      driveCards.length ? sec('一键选盘', h('div.drive-grid', driveCards)) : null,
      sec('存储目录路径', h('div.ops-row', pathIn, pickBtn),
        h('label.hub-mig', migCk, h('span', '同时迁移现有会话与自定义插件'))),
      h('div.dlg-btns', h('button.ngo-btn', { onclick: () => w.close() }, '取消'),
        h('button.ngo-btn.primary', { disabled: !!hi.locked_by_env, onclick: save }, icon('check', 16), '切换存储盘')));
  });
  return w;
}

function openNewSessionWin(store, ui, origin) {
  const api = store?.api || new Api(null);
  const cachedAdapters = store?.adapters;
  let ads = cachedAdapters || {};
  let kix = store?._kitIndex;
  const canPick = typeof window.hbShell?.pickDirectory === 'function';
  const titleIn = h('input.ngo-input', { placeholder: '例如：新项目编排', spellcheck: false });
  const cwdIn = h('input.ngo-input.grow', { value: store?.session?.cwd || '', placeholder: '选择工作区文件夹…', spellcheck: false });
  const pickBtn = canPick ? h('button.ngo-btn', { onclick: async () => {
    const chosen = await window.hbShell.pickDirectory({ title: '选择当前会话的工作区文件夹', defaultPath: cwdIn.value.trim() || undefined });
    if (chosen) {
      cwdIn.value = chosen.replace(/\\/g, '/');
      if (!titleIn.value.trim()) titleIn.value = basename(cwdIn.value);
    }
  } }, icon('folderopen', 16), '浏览…') : null;
  // What the first seat of a new session looks like is data (kit/defaults.json `lead_seat` + `lead_mounts`, served
  // by /api/kit): its id, label, scope, lease policy, and ordered wishes for access / effort of which the first one
  // the chosen harness offers is used. Nothing about it is spelled out here.
  const wish = (wants, offered) => (Array.isArray(wants) ? wants : []).find((x) => Array.isArray(offered) && offered.includes(x));
  const labelIn = h('input.ngo-input', { spellcheck: false });
  let labelTouched = false;
  labelIn.addEventListener('input', () => { labelTouched = true; });
  const pickerSlot = h('div', winLoading('正在读取可用模型…'));
  const accNote = h('div.acc-note');
  let picker, selectionTouched = false;
  const discovering = () => Object.values(ads).some((ad) => ad.discovering === true);
  const sync = (v) => {
    const ad = ads[v.harness] || {};
    const preset = kix?.lead_seat || {};
    if (!labelTouched) labelIn.value = modelName(ads, v.harness, v.model) || preset.label || v.harness || '';
    const acc = wish(preset.access_prefer, ad.access);
    const meta = accessOf(ad).find((a) => a.key === acc);
    fill(accNote, h('span.sf-k', '权限'), acc ? h('b', meta?.label || acc) : h('span', '按厂商默认'), meta?.desc ? h('span.rc-desc', meta.desc) : null);
  };
  const paintPicker = () => {
    const harness = Object.keys(ads)[0];
    if (!harness) return;
    const model = catalogOf(ads[harness])[0]?.id || '';
    const effort = wish(kix?.lead_seat?.effort_prefer, effortsOf(ads[harness], model)) || '';
    const selection = selectionTouched ? picker.value : { harness, model, effort };
    const oldSearch = picker?.el.querySelector('.mp-search');
    const searchFocused = oldSearch && oldSearch === document.activeElement;
    picker = createModelPicker({
      adapters: ads, quotas: store?.quotas, ...selection,
      onChange: (v) => { selectionTouched = true; sync(v); },
      onConfigureApi: (pid, el) => ui.openProviders?.(pid, el || pickerSlot),
      onRefreshModels: async () => {
        const next = await api.adapters(true);
        if (next && Object.keys(next).length) {
          ads = next;
          if (store) { store.adapters = next; store.emit?.('adapters'); }
          picker?.setAdapters(next);
        }
        return next;
      },
    });
    fill(pickerSlot, picker.el, discovering() ? h('div.win-loading-msg',
      h('span.typing', h('i'), h('i'), h('i')), h('span', '正在后台刷新模型列表…')) : null);
    if (oldSearch) {
      const search = picker.el.querySelector('.mp-search');
      search.value = oldSearch.value;
      if (search.value) search.dispatchEvent(new Event('input'));
      if (searchFocused) {
        search.focus({ preventScroll: true });
        search.setSelectionRange(oldSearch.selectionStart, oldSearch.selectionEnd, oldSearch.selectionDirection);
      }
    }
    sync(picker.value);
    createBtn.disabled = busy || entered;
  };
  let made = null; // the session once created: a retry after a failed seat never creates a second one
  let busy = false;
  let entered = false;
  const enter = () => {
    entered = true;
    if (store?.switchSession) {
      w.close();
      store.switchSession(made.id);
      return;
    }
    location.search = `?session=${encodeURIComponent(made.id)}`;
  };
  const go = async () => {
    if (!picker || busy || entered) return;
    busy = true;
    createBtn.disabled = true;
    try {
      const cwd = cwdIn.value.trim() || undefined;
      const title = titleIn.value.trim() || (cwd ? basename(cwd) : '');
      if (!made) {
        const sess = await guard(api.createSession({ title, cwd }), null);
        if (!sess?.id) return;
        made = sess;
      }
      const sApi = new Api(made.id);
      const kit = store?._kitIndex || await kitReady;
      const preset = kit?.lead_seat || {};
      const v = picker.value;
      const hn = v.harness;
      if (hn) {
        const ad = ads[hn] || {};
        const { access_prefer: accWish, effort_prefer: _e, id: presetId, label: presetLabel, ...fields } = preset;
        const seatId = String(presetId || hn).replace(/[^A-Za-z0-9_-]/g, '-');
        const seat = { ...fields, id: seatId, label: labelIn.value.trim() || presetLabel || seatId, custom_label: !!labelTouched, harness: hn,
          model: v.model || undefined, effort: v.effort || undefined,
          mounts: Array.isArray(kit?.lead_mounts) ? kit.lead_mounts : [] };
        const acc = wish(accWish, ad.access); // none of the wishes on offer: the kernel's seat default applies
        if (acc) seat.access = acc;
        try { await sApi.addSeat(seat); }
        catch (e) {
          if (e.status !== 409) { // 409 = the seat is already there from an earlier attempt
            toast(`会话「${made.title || made.id}」已建好，但主控席位没建成：${e.message}。改好上面的参数再点一次「创建」重试，或先「直接进入」之后在拓扑里新建席位。`, 'bad', 12000);
            skipBtn.hidden = false;
            return;
          }
        }
        // the lead pointer is only ever set to a seat that exists
        try { await sApi.patchSession({ lead: seatId }); }
        catch (e) { toast(`主控席位已建好，但没能设为主控：${e.message}。进入后可在席位窗「操作」里设置。`, 'warn', 9000); }
      }
      enter();
    } finally {
      if (!entered) {
        busy = false;
        createBtn.disabled = false;
      }
    }
  };
  const skipBtn = h('button.ngo-btn', { hidden: true, onclick: () => made && !busy && !entered && enter() }, '直接进入');
  const createBtn = h('button.ngo-btn.primary', { onclick: go, disabled: true }, icon('check', 16), '创建');
  paintPicker();
  const body = h('div.seat-form.wide',
    h('div.sf-sec', h('div.ngo-h', '会话与工作区'), h('div.form-grid',
      h('label.ngo-label', '标题'), titleIn,
      h('label.ngo-label', '工作目录'), h('div.ops-row', cwdIn, pickBtn))),
    h('div.sf-sec', h('div.ngo-h', '主控沟通 Agent'),
      h('div.form-grid', h('label.ngo-label', '昵称'), labelIn),
      pickerSlot, accNote),
    h('div.dlg-btns', h('button.ngo-btn', { onclick: () => w.close() }, '取消'), skipBtn, createBtn));
  const w = openWindow({ id: 'newsession', title: '新建会话', icon: 'folderopen', body, origin, fit: true, minW: 560, maxW: 680, maxH: window.innerHeight - 70, at: 'center', dialog: true });
  setTimeout(() => body.isConnected && titleIn.focus(), 40);

  const updateAdapters = (next, cached) => {
    const shared = store?.adapters;
    if (shared !== cached && Object.keys(shared || {}).length) ads = shared;
    else if (Object.keys(next).length) {
      ads = next;
      if (store) store.adapters = next;
    }
    paintPicker();
  };
  let pollTimer = null, retries = 5;
  const pollAdapters = () => {
    if (pollTimer !== null || !retries || !body.isConnected || !discovering()) return;
    pollTimer = setTimeout(async () => {
      if (!body.isConnected || !discovering()) { pollTimer = null; return; }
      retries -= 1;
      const cached = store?.adapters;
      const next = await api.adapters();
      pollTimer = null;
      if (!body.isConnected) return;
      updateAdapters(next, cached);
      pollAdapters();
    }, 1500);
  };
  w.own(() => clearTimeout(pollTimer));
  if (store?.on) {
    w.own(store.on('adapters', () => {
      if (!body.isConnected || !Object.keys(store.adapters || {}).length) return;
      ads = store.adapters;
      if (picker) picker.setAdapters(ads);
      else paintPicker();
    }));
  }
  const kitReady = kix ? Promise.resolve(kix) : api.kitIndex().catch(() => null);
  Promise.all([api.adapters(), kitReady]).then(([next, kit]) => {
    if (!body.isConnected) return;
    kix = store?._kitIndex || kit;
    if (store) store._kitIndex = kix;
    updateAdapters(next, cachedAdapters);
    pollAdapters();
  });
  pollAdapters();
  return w;
}
function openOpsOverviewWin(store, ui, origin) {
  const body = h('div.ops');
  const w = openWindow({ id: 'approvals', title: '调度与运行总览', icon: 'bell', body, origin, fit: true, minW: 520, maxW: 720, maxH: window.innerHeight - 80, at: 'work' });
  const paint = () => {
    if (!body.isConnected) return;
    const approvals = store.approvals || [];
    const blocked = store.blockedItems?.() || [];
    const quietNotices = (store.entries || []).filter((e) => e.data?.kind === 'heartbeat_notice' && e.data?.quiet_suppressed).slice(-8);
    const projects = store.projects || [];
    const quotas = store.quotas || [];
    const tasks = store.subtasks?.tasks || [];
    const conflicts = store.subtasks?.conflicts || [];
    const hbRow = store.heartbeat?.heartbeat || store.heartbeat;
    fill(body,
      (blocked.length || quietNotices.length) ? sec(`受阻与夜间摘要 (${blocked.length + quietNotices.length})`,
        ...blocked.map((it) => h('div.v2-row',
          h(`span.v2-badge.${it.tone === 'bad' ? 'bad' : 'warn'}`, it.text),
          h('span', `${it.label}${it.detail ? ' · ' + String(it.detail).slice(0, 72) : ''}`),
          h('span.grow'),
          it.seat ? h('button.ngo-btn', { onclick: (ev) => ui.openSeat(it.seat, ev.currentTarget, 'ops') }, '打开席位') : null)),
        ...quietNotices.map((n) => h('div.v2-row',
          h('span.v2-badge.warn', '夜间汇总'),
          h('span', String(n.text || '').slice(0, 96)),
          h('span.grow'),
          h('button.ngo-btn', { onclick: () => ui.flashEntry?.(n.seq) }, '#' + n.seq)))) : null,
      sec(`待审批 (${approvals.length})`, approvals.length ? approvals.map((a) => {
        const approveBtn = h('button.ngo-btn.primary', { onclick: async () => {
          approveBtn.disabled = true; rejectBtn.disabled = true;
          try { await guard(store.api.decideApproval(a.id, 'approve'), '已批准'); await store.refreshApprovals(); await store.refreshState(); }
          finally { if (approveBtn.isConnected) { approveBtn.disabled = false; rejectBtn.disabled = false; } }
        } }, '批准');
        const rejectBtn = h('button.ngo-btn.danger', { onclick: async () => {
          approveBtn.disabled = true; rejectBtn.disabled = true;
          try { await guard(store.api.decideApproval(a.id, 'reject'), '已拒绝'); await store.refreshApprovals(); await store.refreshState(); }
          finally { if (rejectBtn.isConnected) { approveBtn.disabled = false; rejectBtn.disabled = false; } }
        } }, '拒绝');
        return h('div.v2-row',
          h('span.v2-badge.warn', a.requester_seat || '—'),
          h('span', `${a.action || 'dispatch'} · ${a.payload?.seat_id || ''} ${(a.payload?.text || '').slice(0, 80)}`),
          a.payload?.effect_tier ? h('span.v2-badge', a.payload.effect_tier) : null,
          h('span.grow'), approveBtn, rejectBtn);
      }) : h('div.v2-row', '无待批项')),
      sec(`长任务项目 (${projects.length})`, projects.length ? projects.map((p) => {
        const paused = !!p.paused;
        return h('div.v2-row',
          h('span.v2-badge', p.id),
          h(`span.v2-badge${paused ? '.warn' : ''}`, paused ? '已暂停' : (p.status || 'active')),
          h('span', String(p.goal || '').slice(0, 60)),
          h('span.grow'),
          paused
            ? h('button.ngo-btn', { onclick: () => guard(store.api.resumeProject(p.id).then(() => store.refreshState()), '已恢复') }, '恢复')
            : h('button.ngo-btn', { onclick: () => guard(store.api.pauseProject(p.id).then(() => store.refreshState()), '已暂停') }, '暂停'),
          p.status !== 'completed' ? h('button.ngo-btn.primary', { onclick: () => guard(store.api.closeProject(p.id, false).then(() => store.refreshState()), '已校验关闭') }, '关闭') : null);
      }) : h('div.v2-row', '无')),
      sec('三方配额与巡检',
        h('div.ops-row',
          h('button.ngo-btn', { onclick: () => guard(store.refreshQuotas(true), '已刷新配额') }, icon('refresh', 16), '刷新配额'),
          h('button.ngo-btn', { onclick: () => guard(store.api.heartbeat(true).then((r) => { store.heartbeat = r; paint(); }), '已完成巡检') }, '立即巡检'),
          h('button.ngo-btn', { onclick: () => guard(store.api.runMeta('curator'), '已触发整理') }, '运行 Curator'),
          h('button.ngo-btn', { onclick: () => guard(store.api.runMeta('critic'), '已触发审视') }, '运行 Critic')),
        quotas.length ? h('div.v2-sec', quotas.map((q) => {
          const pct = q.status_state === 'unknown' || q.used_ratio == null
            ? '统计中'
            : `余 ${Math.max(0, Math.min(100, Math.round((1 - Number(q.used_ratio || 0)) * 100)))}%`;
          const extra = (q.pools || []).filter((p) => p.status_state !== 'unknown' && p.used_ratio != null && p.window_name);
          return h('div.v2-row', h('span.v2-badge', q.vendor || '—'), h('span', `状态: ${q.status_state || 'unknown'}`), h('span.v2-badge', pct),
            extra.length > 1 ? h('span', extra.map((p) => `${p.window_name.replace(/\s*Limit Remaining/i, '')} 余 ${Math.max(0, Math.min(100, Math.round((1 - Number(p.used_ratio || 0)) * 100)))}%`).join(' · ')) : null,
            q.source ? h('span', q.source) : null);
        })) : null,
        hbRow ? h('div.v2-row', h('span.v2-badge', '心跳'), h('span', `轮次 ${hbRow.metrics?.inflight_turns ?? 0} · 静默 ${Math.round(hbRow.metrics?.max_silence_sec ?? 0)}s`)) : null),
      sec(`子任务 (${tasks.length}${conflicts.length ? ` · 冲突 ${conflicts.length}` : ''})`,
        tasks.length ? tasks.slice(-12).map((t) => h('div.v2-row', h('span.v2-badge', t.task_id), h('span.v2-badge', t.status || '—'), h('span', t.assignee || t.parent_turn_id || ''))) : h('div.v2-row', '无')));
  };
  paint();
  w.own(store.on('state', paint));
  w.own(store.on('v2', paint));
  w.own(store.on('approvals', paint));
  w.own(store.on('quotas', paint));
  w.own(store.on('subtasks', paint));
  w.own(store.on('browser', paint));
  w.own(store.on('live', rafThrottle(paint)));
  return w;
}

function openProvidersWin(store, ui, origin, opts = {}) {
  const api = store?.api || new Api(null);
  const body = h('div.prov-win', winLoading('正在读取 API 通道配置…'));
  const w = openWindow({ id: 'providers', title: 'API 密钥与通道', icon: 'lock', body, origin, fit: true, minW: 620, maxW: 780, maxH: window.innerHeight - 80, at: 'work' });
  const load = async () => {
    let list;
    try { list = await api.providers(); }
    catch (e) {
      if (!body.isConnected) return;
      fill(body, h('div.prov-test-res.bad', `加载失败：${e.message}`));
      return;
    }
    if (!body.isConnected) return;
    const cards = list.map((p) => {
      const focused = opts.providerId === p.id;
      const keyIn = h('input.ngo-input', {
        type: 'password',
        spellcheck: false,
        autocomplete: 'new-password',
        placeholder: p.has_stored_key ? `已保存（${p.masked_key}），留空保持不变` : (p.key_placeholder || '填入 API Key'),
      });
      const eyeBtn = h('button.ngo-btn', { type: 'button', title: '显示/隐藏密钥' }, icon('eye', 14));
      eyeBtn.onclick = () => {
        const next = keyIn.type === 'password' ? 'text' : 'password';
        keyIn.type = next;
        fill(eyeBtn, icon(next === 'text' ? 'eye-off' : 'eye', 14));
      };
      const urlIn = h('input.ngo-input.prov-url-in', {
        type: 'text',
        spellcheck: false,
        value: p.base_url || '',
        placeholder: p.default_base_url || '',
      });
      let wireMode = p.wire_mode || 'auto';
      const wireRow = p.supports_wire_mode ? h('div.ngo-seg',
        [['auto', '自动'], ['responses', 'Responses'], ['chat', 'Chat']].map(([k, lbl]) => {
          const btn = h('button', { type: 'button', role: 'radio', 'aria-checked': String(wireMode === k) }, lbl);
          btn.onclick = () => {
            wireMode = k;
            for (const b of wireRow.children) b.setAttribute('aria-checked', String(b === btn));
          };
          return btn;
        })) : null;

      const badgeText = p.source === 'store' ? `已配置（本地 · ${p.masked_key}）`
        : p.source === 'env' ? `已配置（环境变量 · ${p.masked_key}）`
          : '未配置';
      const badgeCls = p.configured ? 'ok' : 'warn';
      const testOut = h('div.prov-test-res', { hidden: true });
      const testBtn = h('button.ngo-btn', { type: 'button' }, icon('refresh', 14), '测试并拉取模型');
      const saveBtn = h('button.ngo-btn.primary', { type: 'button' }, icon('check', 14), '保存');
      const clearBtn = p.has_stored_key ? confirmBtn('清除本地密钥', 'danger', async () => {
        const res = await api.clearProvider(p.id);
        if (res?.adapters && store) { store.adapters = res.adapters; store.emit?.('adapters'); store.emit?.('state'); }
        else await store?.refreshAdapters?.(false);
        toast(`已清除 ${p.label} 的本地密钥`, 'ok', 2200);
        opts.onSaved?.();
        await load();
      }, '确认清除') : null;

      testBtn.onclick = async () => {
        testBtn.disabled = true;
        saveBtn.disabled = true;
        testOut.hidden = false;
        testOut.className = 'prov-test-res';
        testOut.textContent = '正在测试连接并获取模型列表…';
        try {
          const payload = { base_url: urlIn.value.trim(), save_cache: true };
          if (keyIn.value.trim()) payload.api_key = keyIn.value.trim();
          if (p.supports_wire_mode) payload.wire_mode = wireMode;
          const r = await api.testProvider(p.id, payload);
          if (!body.isConnected) return;
          if (r.reachable) {
            testOut.className = 'prov-test-res ok';
            const lat = r.latency_ms != null ? ` · ${r.latency_ms} ms` : '';
            testOut.textContent = `✓ ${r.message || `已获取 ${r.model_count || 0} 个模型`}${lat}`;
            if (!keyIn.value.trim()) await store?.refreshAdapters?.(false);
          } else {
            testOut.className = 'prov-test-res bad';
            testOut.textContent = `× ${r.error || '连接失败'}`;
          }
        } catch (e) {
          if (!body.isConnected) return;
          testOut.className = 'prov-test-res bad';
          testOut.textContent = `× ${e.message}`;
        } finally {
          if (testBtn.isConnected) { testBtn.disabled = false; saveBtn.disabled = false; }
        }
      };

      saveBtn.onclick = async () => {
        saveBtn.disabled = true;
        try {
          const payload = { base_url: urlIn.value.trim() };
          if (keyIn.value.trim()) payload.api_key = keyIn.value.trim();
          if (p.supports_wire_mode) payload.wire_mode = wireMode;
          const res = await api.saveProvider(p.id, payload);
          if (res?.adapters && store) { store.adapters = res.adapters; store.emit?.('adapters'); store.emit?.('state'); }
          else await store?.refreshAdapters?.(false);
          toast(`✓ 已保存 ${p.label}`, 'ok', 2200);
          opts.onSaved?.();
          await load();
        } catch (e) {
          toast(`保存失败：${e.message}`, 'bad', 5000);
        } finally {
          if (saveBtn.isConnected) saveBtn.disabled = false;
        }
      };

      return h(`div.prov-card${focused ? '.focus' : ''}`, { dataset: { provider: p.id } },
        h('div.prov-head',
          h('span.prov-title', `${p.vendor} · ${p.label}`),
          h(`span.prov-badge.${badgeCls}`, badgeText)),
        h('div.prov-grid',
          h('label.ngo-label', 'API Key'),
          h('div.prov-key-row', keyIn, eyeBtn),
          h('label.ngo-label', 'Base URL'),
          urlIn,
          p.supports_wire_mode ? h('label.ngo-label', '协议') : null,
          wireRow),
        h('div.prov-hint', `${p.env_keys?.length ? `环境变量：${p.env_keys.join(' / ')}。` : ''}${p.docs_hint || ''}`),
        h('div.prov-acts', testBtn, saveBtn, clearBtn),
        testOut);
    });

    fill(body,
      h('div.prov-note', icon('lock', 16), h('span', '密钥仅保存在本地数据仓 api_keys.json（不会写入会话日志或 Git）；未填时自动读取系统环境变量。')),
      h('div.prov-list', cards));
    if (opts.providerId) {
      const target = body.querySelector(`.prov-card[data-provider="${CSS.escape(opts.providerId)}"]`);
      target?.scrollIntoView({ block: 'nearest' });
    }
  };
  load();
  return w;
}

export { menu, findWin, glyph };
