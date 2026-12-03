// Graphical seat language shared by the chat head (tree root), topology nodes and windows.
// Load = a cell gauge; cache = a flame while warm, a snowflake once cold (paler in between; no lease = nothing);
// running = bouncing avatar + typing dots; queue = stacked envelopes.
// Exact numbers only ever go into the hover bubble and the second / third level.
import { h, seatColor, glyph, fmtNum, fmtDur, fmtTime, clamp, icon, HUMAN } from './util.js';
import { tip } from './tip.js';

export const CELLS = 8;

/** 0..1 context load: ctx_tokens against the seat's lease_policy cap, the window the CLI itself reported, or the
 *  adapter's ctx_window; else a log scale. */
export function loadFrac(seat, adapters) {
  const raw = seat?.metrics?.ctx_tokens;
  const cap = capOf(seat, adapters);
  if (raw == null) return { frac: 0, ctx: null, cap, scale: 'unknown' };
  const ctx = Number(raw);
  if (!Number.isFinite(ctx) || ctx <= 0) return { frac: 0, ctx: 0, cap, scale: cap ? 'cap' : 'none' };
  if (cap > 0) return { frac: clamp(ctx / cap, 0, 1), ctx, cap, scale: 'cap' };
  return { frac: clamp(Math.log10(Math.max(ctx, 1000) / 1000) / 3, 0.04, 1), ctx, cap: null, scale: 'log' };
}
export function capOf(seat, adapters) { return Number(seat?.lease_policy?.max_ctx_tokens || seat?.metrics?.ctx_window || adapters?.[seat?.harness]?.ctx_window || 0) || null; }

/** Cache temperature: bucket 0 (hot) .. 4 (cold), 'none' without a lease; `warm` = 1..0 share of the TTL left. */
export function cacheTemp(seat, adapters) {
  if (!seat || seat.cache === 'none' || !(seat.lease && seat.lease.handle)) return { bucket: 'none', warm: 0 };
  if (seat.cache === 'unknown') return { bucket: 'unknown', idle: seat.idle_sec, ttl: null, warm: 0 };
  const ttl = Number(adapters?.[seat.harness]?.cache_ttl_sec || 0);
  const idle = seat.idle_sec;
  if (seat.cache === 'cold') return { bucket: 4, idle, ttl, warm: 0 };
  if (!ttl || idle == null) return { bucket: seat.cache === 'hot' ? 0 : 4, idle, ttl, warm: seat.cache === 'hot' ? 1 : 0 };
  const warm = clamp(1 - idle / ttl, 0, 1);
  return { bucket: clamp(Math.floor((idle / ttl) * 4), 0, 3), idle, ttl, warm, left: Math.max(0, ttl - idle) };
}
const TEMP_VARS = ['--ngo-pink', '--ngo-rose', '--ngo-orchid', '--ngo-graph-track', '--ngo-ice'];
export const tempVar = (b) => (b === 'none' || b === 'unknown' ? '--ngo-body' : TEMP_VARS[b]);

export function avatar(id, label, { size = 32, running = false, cls = '' } = {}) {
  return h(`div.av${running ? '.bounce' : ''}${cls ? '.' + cls : ''}`, { style: { '--seat': seatColor(id), width: size + 'px', height: size + 'px', 'font-size': (size >= 32 ? 16 : 12) + 'px' } }, glyph(label || id));
}

export function cells(frac, n = CELLS) {
  const k = frac > 0 ? Math.max(1, Math.round(frac * n)) : 0;
  return h('span.cells', Array.from({ length: n }, (_, i) => h(`i${i < k ? '.on' : ''}${i < k && frac > 0.8 ? '.hi' : ''}`)));
}

/** Cache warmth: a flame while the cache is warm (paler in its last half before cooling), a snowflake once it is
 *  about to go or has gone cold, nothing when the seat holds no lease. The exact time left is in the hover bubble. */
export function thermo(temp, big = false) {
  if (temp.bucket === 'none' || temp.bucket === 'unknown') return null;
  const name = temp.bucket >= 3 ? 'snowflake' : 'flame';
  return h(`span.cache-ico.b${temp.bucket}`, icon(name, big ? 64 : 16));
}
export const swatch = thermo;

export function typing() { return h('span.typing', h('i'), h('i'), h('i')); }

/** A turn's tool calls as a strip that never outgrows its line: at most `max` cells; past that each cell stands for
 *  several consecutive calls (filled = done, blinking = the newest call, still running). `ahead` empty cells follow while the
 *  turn is still going. Hover: the call itself for a one-call cell, else which calls the cell covers. */
export function toolCells(tools, { max = 24, ahead = 0, tipFor = null } = {}) {
  const list = tools || [];
  const per = Math.max(1, Math.ceil(list.length / max));
  // only the newest call can still be running; an older one without an end event is simply over
  const running = list.length && !list[list.length - 1].done ? list.length - 1 : -1;
  const cells = [];
  for (let i = 0; i < list.length; i += per) {
    const group = list.slice(i, i + per);
    const hasSub = group.some((x) => x.subagent);
    const sq = h(`i${running >= i && running < i + per ? '.run' : '.done'}${hasSub ? '.sub' : ''}`);
    tip(sq, () => (group.length === 1 && tipFor ? tipFor(group[0])
      : kv([['调用', `${i + 1}–${i + group.length}`], ['工具', [...new Set(group.map((x) => (x.subagent ? '子任务·' : '') + (x.name || ''))).filter(Boolean)].join(' · ') || '—']])));
    cells.push(sq);
  }
  for (let k = Math.max(0, Math.min(ahead, max - cells.length)); k > 0; k--) cells.push(h('i'));
  return h('span.ws-cells', cells);
}

/** A plan's progress drawn, not written: one cell per step (grouped past `max`), the finished ones filled and the
 *  one in hand blinking. The numbers and the step's name are a hover away. */
export function planCells(plan, { max = 16 } = {}) {
  const total = Number(plan.total) || 0;
  const done = Math.min(total, Number(plan.done) || 0);
  const per = Math.max(1, Math.ceil(total / max));
  const cells = [];
  for (let i = 0; i < total; i += per) cells.push(h(i + per <= done ? 'i.done' : i <= done ? 'i.run' : 'i'));
  return tip(h('span.ws-cells.plan', cells), () => kv([['计划', `${done}/${total}`], plan.current ? ['正在做', String(plan.current).slice(0, 60)] : null]));
}

export function envelopes(n) {
  if (!n) return null;
  const k = Math.min(n, 4);
  return h('span.envs', { style: { width: 16 + (k - 1) * 5 + 'px' } }, Array.from({ length: k }, (_, i) => h('span.env', { style: { left: i * 5 + 'px', top: -i * 2 + 'px' } })));
}

/** The meters strip (load gauge + cache thermometer) with an exact-numbers hover bubble. */
export function meters(seat, adapters) {
  const L = loadFrac(seat, adapters);
  const T = cacheTemp(seat, adapters);
  const el = h('span.meters', cells(L.frac), thermo(T));
  tip(el, () => {
    const m = seat.metrics || {};
    const ctxText = L.ctx == null ? '统计中' : fmtNum(L.ctx);
    return kv([
      ['上下文', ctxText + (L.cap ? ` / ${fmtNum(L.cap)}` : L.scale === 'log' ? '（对数刻度）' : '')],
      ['缓存', `${seat.cache === 'unknown' ? '未知' : (seat.cache || '—')}${T.ttl && T.left != null ? ` · 距变冷 ${fmtDur(T.left)} / ${fmtDur(T.ttl)}` : ''}`],
      ['命中', seat.cache_hit != null ? (seat.cache_hit * 100).toFixed(1) + '%' : '—'],
      ['input / cache_read / cache_write / output', [m.input, m.cache_read, m.cache_write, m.output].map(fmtNum).join(' / ')],
      ['last_active', fmtTime(m.last_active)],
    ]);
  });
  return el;
}

export function kv(rows, title) {
  return h('div.kv', title ? h('div.kv-title', title) : null, h('table', rows.filter(Boolean).map(([k, v]) => h('tr', h('th', k), h('td', v == null ? '—' : v)))));
}

export function seatTip(el, store, id) {
  tip(el, () => {
    const s = store.seat(id);
    if (!s) return null;
    return kv([
      ['id', s.id], ['harness', s.harness], ['model', s.model], ['effort', s.effort], ['access', s.access], ['scope', s.scope],
      ['lease', s.lease?.handle ? `${String(s.lease.handle).slice(0, 12)}… · turns ${s.lease.turns ?? 0}` : '—'],
    ], s.label || s.id);
  });
}

export const IC = (n, s) => icon(n, s);

/** Open asks this seat is waiting on *you* for (the yellow "!"); asks to other seats are their business. */
export function asksForYou(store, id) {
  return (store.state?.asks || []).filter((a) => a.from === id && a.state === 'open' && (a.to || []).includes(HUMAN));
}

/* ---------------------------------------------------------------- TaskManager rows (second level only) */
/** Prompt-side tokens a turn carried (its context load) and the share of them served from cache. */
export function turnLoad(t) { const u = t?.usage || {}; return Number(u.input || 0) + Number(u.cache_read || 0) + Number(u.cache_write || 0); }
export function turnHit(t) { const tot = turnLoad(t); return tot ? Number(t.usage?.cache_read || 0) / tot : null; }

/** What a turn cost at API prices, where its CLI reports it (usage.cost_usd), else null. Nobody on a subscription is
 *  billed this, but it is the one figure that compares turns honestly: token counts are swamped by cached reads (a turn
 *  can read 60 million cached tokens and still be cheap per token). */
export function turnCost(t) { const c = t?.usage?.cost_usd; return c == null || !Number.isFinite(Number(c)) ? null : Number(c); }
export const fmtCost = (c) => (c == null ? '—' : '$' + (c < 10 ? c.toFixed(2) : c.toFixed(1)));

/** A stepped bar history (one bar per turn), newest on the right; `hot` marks bars (e.g. the running turn). */
export function barGraph(vals, { max = null, slots = null, tips = null, onClick = null, hot = null } = {}) {
  slots = slots || Math.min(20, Math.max(8, vals.length));
  const v = vals.slice(-slots);
  const top = max || Math.max(1, ...v.map((x) => x || 0)) * 1.08;
  const pad = Math.max(0, slots - v.length);
  return h('div.st-graph', { style: { '--slots': slots } },
    Array.from({ length: pad }, () => h('i.empty')),
    v.map((x, i) => {
      const k = vals.length - v.length + i;
      const b = h(`i${x == null ? '.none' : ''}${hot && hot(k) ? '.hot' : ''}`, { style: { height: x == null ? '2px' : Math.max(2, Math.round((x / top) * 100)) + '%' } });
      if (tips) tip(b, () => tips(k));
      if (onClick) { b.classList.add('click'); b.onclick = () => onClick(k); }
      return b;
    }));
}
/** `.ngo-status-row`: small picture · label over a big value with a grey denominator · the graph. */
export function statusRow(pic, label, value, small, graph, extra = null) {
  return h('div.ngo-status-row.st-row', pic, h('div.st-lv', h('div.ngo-status-label', label), h('div.ngo-status-val', value, small != null ? h('small', small) : null), extra), graph || h('span'));
}
