// Third level: a full-height inspector sliding in from the right edge, one at a time, with a breadcrumb.
// Raw material only: prompt.md, argv, usage table, the raw event stream, diff.patch, stderr, raw JSON. Monospace,
// selectable. This is the one place where parameter names and number strings are the content.
import { h, fill, fmtNum, fmtTime, icon } from './util.js';

export function initInspector(el, ui) {
  const crumbs = h('div.in-crumbs');
  const tabsEl = h('div.ngo-tabs.in-tabs');
  const pane = h('div.in-pane');
  const closeBtn = h('button.ngo-winbtn.close');
  el.append(h('div.in-bar', crumbs, h('span.grow'), closeBtn), tabsEl, pane);
  let currentKey = null;
  let request = 0;
  let paintVersion = 0;
  const close = () => { currentKey = null; request++; paintVersion++; el.classList.remove('open'); };
  closeBtn.onclick = close;
  el.addEventListener('hb-close', close);

  function begin(key) {
    if (currentKey === key) { close(); return null; }
    currentKey = key;
    paintVersion++;
    return ++request;
  }

  function show(path, tabs, cur) {
    fill(crumbs, path.map((p, i) => [i ? h('span.in-sep', '›') : null, h('span.in-crumb', p)]));
    const paint = async (k) => {
      const version = ++paintVersion;
      fill(tabsEl, tabs.map((t) => h(`button.ngo-tab${t.k === k ? '.active' : ''}`, { onclick: () => paint(t.k) }, t.label)));
      fill(pane, h('div.in-skel', h('i'), h('i'), h('i'), h('i')));
      const t = tabs.find((x) => x.k === k) || tabs[0];
      let node;
      try { node = await t.render(); } catch (e) { node = pre(String(e.message || e)); }
      if (version === paintVersion) fill(pane, node);
    };
    el.classList.add('open');
    paint(cur || tabs[0].k);
  }
  const pre = (text, cls = '') => h(`pre.in-pre${cls ? '.' + cls : ''}`, text == null || text === '' ? '—' : String(text));
  const diffPre = (text) => {
    if (!text) return pre('—');
    return h('pre.in-pre.diff', String(text).split('\n').map((l) => h(`span.dl${l.startsWith('+') && !l.startsWith('+++') ? '.add' : l.startsWith('-') && !l.startsWith('---') ? '.del' : l.startsWith('@@') ? '.hunk' : ''}`, l + '\n')));
  };

  ui.inspectTurn = async (tid, tab = 'prompt') => {
    const version = begin('turn:' + tid + ':' + tab);
    if (version == null) return;
    const store = ui.store;
    const api = store.api;
    const t = await api.turn(tid).catch(() => null);
    if (version !== request) return;
    if (!t) { close(); return; }
    const seatLabel = store.label(t.seat);
    const usageTable = () => {
      const u = t.usage || {};
      const rows = Object.entries(u).filter(([, v]) => typeof v !== 'object');
      const outcome = t.frozen_outcome || {};
      return h('table.in-table', h('tr', h('th', 'key'), h('th', 'value')), rows.map(([k, v]) => h('tr', h('td', k), h('td', typeof v === 'number' ? fmtNum(v) : String(v)))),
        h('tr', h('td', 'started'), h('td', fmtTime(t.started))), h('tr', h('td', 'ended'), h('td', fmtTime(t.ended))),
        h('tr', h('td', 'status'), h('td', t.status)),
        h('tr', h('td', 'delivery'), h('td', outcome.effective_delivery_status || t.delivery_status || '—')),
        outcome.claimed_receipt_status ? h('tr', h('td', 'claimed_receipt'), h('td', String(outcome.claimed_receipt_status))) : null,
        h('tr', h('td', 'exit_code'), h('td', String(t.exit_code ?? '—'))),
        outcome.host_verified != null ? h('tr', h('td', 'host_verified'), h('td', String(outcome.host_verified))) : null);
    };
    show([seatLabel, `回合 ${tid}`, tab], [
      { k: 'prompt', label: 'prompt.md', render: async () => pre(await api.turnFile(tid, 'prompt.md')) },
      { k: 'argv', label: 'argv', render: async () => pre((t.argv || []).map((a) => (/[\s"]/.test(a) ? JSON.stringify(a) : a)).join(' \\\n  ')) },
      { k: 'usage', label: '用量', render: async () => usageTable() },
      { k: 'events', label: '事件流', render: async () => pre((await api.turnLive(tid)).map((e) => JSON.stringify(e)).join('\n')) },
      { k: 'raw', label: 'events.jsonl', render: async () => pre(await api.turnFile(tid, 'events.jsonl')) },
      { k: 'diff', label: 'diff.patch', render: async () => {
        const p = await api.turnPatch(tid);
        if (!p) return pre('—');
        const label = p.kind === 'candidate' ? '观测候选改动 (candidate.patch)' : '已核验改动 (diff.patch)';
        return h('div', h('div.in-table', h('span.v2-badge', label)), diffPre(p.text));
      } },
      { k: 'stderr', label: 'stderr', render: async () => pre(await api.turnFile(tid, 'stderr.log')) },
      { k: 'json', label: 'turn.json', render: async () => pre(JSON.stringify(t, null, 2)) },
    ], tab);
  };
  ui.inspectDiff = (title, text) => {
    if (begin('diff:' + title) == null) return;
    show(String(title).split(' › '), [{ k: 'diff', label: 'diff', render: async () => diffPre(text) }], 'diff');
  };
  ui.inspectJSON = (title, obj) => {
    if (begin('json:' + title) == null) return;
    const parts = String(title).split(' › ');
    show(parts, [{ k: 'json', label: 'JSON', render: async () => pre(JSON.stringify(obj, null, 2)) }], 'json');
  };
  void icon;
}
