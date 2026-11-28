// Shared renderers for log entries (used by the chat column and the board stream).
// `kind` is a free string: anything unknown renders as a plain entry with its kind shown as a tag.
import { h, rich, fmtTime, fmtTokens, seatStyle, basename } from './util.js';

const KIND_LABEL = { pin: '共识', ask: '待拍板', worklog: '自主决策', note: '批注', mark: '标记' };
const OP_LABEL = { pin: '钉为共识', veto: '否决', accept: '接受', unpin: '摘除', resolve: '已解决', done: '已执行', dismiss: '忽略' };
const STATE_LABEL = { active: '生效', proposed: '提议中', removed: '已摘除', open: '未决', resolved: '已解决', pinned: '已钉', vetoed: '已否决', done: '已执行', dismissed: '已忽略' };

export const stateLabel = (s) => STATE_LABEL[s] || s;
export const opLabel = (s) => OP_LABEL[s] || s;

export function who(id, { you = '你' } = {}) {
  return h('span.who', { style: seatStyle(id), class: id === 'you' ? 'is-you' : '' }, id === 'you' ? you : id);
}
export function toList(to) {
  const arr = Array.isArray(to) ? to : to ? [to] : [];
  if (!arr.length) return null;
  return h('span.to', '→ ', arr.map((t, i) => [i ? h('span.sep', ', ') : null, t === '*' ? h('span.who.all', '全场') : who(t)]));
}

export function refLabel(ref) {
  const name = basename(ref.path || ref.url || '') || ref.path || ref.url || '?';
  return `${name}${ref.locator ? ' @ ' + ref.locator : ''}`;
}
export function refChip(ref, store) {
  return h('button.ref-chip', {
    title: [ref.path || ref.url, ref.step != null ? `第 ${ref.step} 步` : '', ref.lens ? `插件 ${ref.lens}` : '', ref.excerpt ? `「${ref.excerpt}」` : ''].filter(Boolean).join('\n'),
    onclick: (e) => { e.stopPropagation(); store.emit('open-ref', ref); },
  }, h('span.ref-ico', '↳'), h('span.ref-txt', refLabel(ref)), ref.step != null ? h('span.ref-step', `#${ref.step}`) : null);
}

export function signalTags(e) {
  const sig = (e.data && Array.isArray(e.data.signals) ? e.data.signals : []).filter(Boolean);
  if (!sig.length) return null;
  return h('span.signals', sig.map((s) => {
    const str = typeof s === 'string' ? s : s.name || JSON.stringify(s);
    const bad = /fail|nonzero|timeout|stopped|dropped|no_reply|error/i.test(str);
    return h('span.sig', { class: bad ? 'warn' : '', title: '回合旁路信号（只提示不拦截）' }, str);
  }));
}
function usageTag(e) {
  const u = e.data && e.data.usage;
  if (!u || typeof u !== 'object') return null;
  const parts = [];
  if (u.input != null) parts.push(`入 ${fmtTokens(u.input)}`);
  if (u.cache_read) parts.push(`缓存读 ${fmtTokens(u.cache_read)}`);
  if (u.cache_write) parts.push(`缓存写 ${fmtTokens(u.cache_write)}`);
  if (u.output != null) parts.push(`出 ${fmtTokens(u.output)}`);
  return parts.length ? h('span.usage.mono', { title: 'token 用量' }, parts.join(' · ')) : null;
}

/** One entry row. opts: {to:true, compact:false, store, actions:Node} */
export function entryView(e, store, opts = {}) {
  const kind = e.kind || 'msg';
  const isMark = kind === 'mark';
  const tag = kind !== 'msg' ? h('span.kind', { class: `k-${kind.replace(/[^a-z0-9_-]/gi, '')}` }, KIND_LABEL[kind] || kind) : null;
  const st = e.state && kind !== 'msg' && kind !== 'mark' ? h('span.state', { class: `s-${e.state}` }, stateLabel(e.state)) : null;
  const re = e.re != null ? h('button.re', { title: `回复 #${e.re}`, onclick: (ev) => { ev.stopPropagation(); store.emit('jump', e.re); } }, `↩${e.re}`) : null;
  const head = h('div.e-head',
    who(e.from),
    opts.to !== false ? toList(e.to) : null,
    tag, st, re,
    h('span.grow'),
    signalTags(e),
    h('span.seq.mono', `#${e.seq}`),
    h('span.time.mono', fmtTime(e.ts)));
  let body;
  if (isMark) {
    const op = e.data && e.data.op;
    const target = store.bySeq.get(e.re);
    body = h('div.e-body.mark-body', h('span.op', opLabel(op)), ' ',
      target ? h('span.muted', `#${e.re}「${String(target.text || '').slice(0, 40)}」`) : h('span.muted', `#${e.re}`),
      e.text ? h('span', '：', e.text) : null);
  } else {
    body = h('div.e-body', { html: rich(e.text) });
  }
  const refs = Array.isArray(e.refs) && e.refs.length ? h('div.refs', e.refs.map((r) => refChip(r, store))) : null;
  return h('div.entry', {
    class: `kind-${kind.replace(/[^a-z0-9_-]/gi, '')} ${e.from === 'you' ? 'from-you' : ''} ${opts.dim ? 'dim' : ''}`,
    style: seatStyle(e.from), dataset: { seq: e.seq },
  }, head, body, refs, usageTag(e), opts.actions || null);
}

/** A running turn: thinking, tool calls, streaming text. */
export function liveTurnView(t) {
  const tools = t.tools.slice(-6).map((x) => h('span.tool', { class: x.done ? (x.ok === false ? 'bad' : 'done') : 'run', title: typeof x.input === 'string' ? x.input : JSON.stringify(x.input || '') },
    h('span.tool-n', x.name), x.input ? h('span.tool-a', typeof x.input === 'string' ? x.input : JSON.stringify(x.input)) : null));
  const more = t.tools.length > 6 ? h('span.tool.more', `+${t.tools.length - 6}`) : null;
  return h('div.entry.live-turn', { style: seatStyle(t.seat), class: t.ended ? 'ended' : '' },
    h('div.e-head', who(t.seat), h('span.live-dot'), h('span.live-lbl', t.ended ? (t.status === 'done' ? '回合结束，等待回复入板…' : `回合${t.status === 'stopped' ? '已停止' : '结束：' + t.status}`) : '回合进行中'),
      h('span.grow'), h('span.seq.mono', t.id)),
    t.thinking ? h('details.thinking', h('summary', '思考', h('span.muted', ` · ${t.thinking.length} 字`)), h('div.think-body', t.thinking.slice(-1600))) : null,
    tools.length ? h('div.tools', tools, more) : null,
    t.files.length ? h('div.refs', t.files.slice(-4).map((p) => h('span.ref-chip.static', h('span.ref-ico', '✎'), basename(p)))) : null,
    t.text ? h('div.e-body.streaming', { html: rich(t.text) }) : h('div.e-body.muted.streaming', '…'));
}
