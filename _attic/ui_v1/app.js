// Bootstrap + store. The store is only a cache of what §4 returned; every write goes through api.js
// and comes back as an SSE event (or a /state refresh) before the UI shows it.
import { createApi } from './api.js';
import { h, fill, $, toast, guard, debounce, modal } from './util.js';
import { initLeft } from './left.js';
import { initBoard } from './board.js';
import { initStage } from './stage.js';

const params = new URLSearchParams(location.search);

/* ---------------------------------------------------------------- theme */
const THEME_KEY = 'hb.theme';
export function setTheme(t) {
  document.documentElement.dataset.theme = t;
  try { localStorage.setItem(THEME_KEY, t); } catch {}
  store.emit('theme');
}
setThemeEarly(params.get('theme') || safeGet(THEME_KEY) || 'dark');
function setThemeEarly(t) { document.documentElement.dataset.theme = t === 'light' ? 'light' : 'dark'; }
function safeGet(k) { try { return localStorage.getItem(k); } catch { return null; } }

/* ---------------------------------------------------------------- store */
export const store = {
  params,
  api: null,
  session: null,
  seq: 0,
  seats: [],
  entries: [],
  bySeq: new Map(),
  pins: [], asks: [], worklog: [], proposals: [], notes: [],
  propState: new Map(),
  turns: [],
  steps: [],
  targets: [],
  lenses: { rev: null, list: [] },
  live: new Map(), // turn id → {seat, started, thinking, text, tools[], files[], usage, ended}
  doneTurns: new Set(), // turns whose reply entry is on the board: late turn events must not resurrect them
  selectedSeat: null,
  _subs: new Map(),
  on(topic, fn) { (this._subs.get(topic) || this._subs.set(topic, new Set()).get(topic)).add(fn); },
  emit(topic, arg) { for (const fn of this._subs.get(topic) || []) { try { fn(arg); } catch (e) { console.error(`[store:${topic}]`, e); } } },

  seat(id) { return this.seats.find((s) => s.id === id) || null; },
  get lead() { return this.session?.lead || this.seats[0]?.id || null; },
  isRunning(id) {
    const s = this.seat(id);
    if (s && typeof s.running === 'boolean' && s.running) return true;
    if ([...this.live.values()].some((t) => t.seat === id && !t.ended)) return true;
    return this.turns.some((t) => t.seat === id && t.status === 'running');
  },
  select(id) { this.selectedSeat = id; this.emit('select', id); },

  /** Merge a /state payload. */
  applyState(st) {
    if (!st) return;
    if (st.session) this.session = st.session;
    if (typeof st.seq === 'number') this.seq = Math.max(this.seq, st.seq);
    if (Array.isArray(st.seats)) this.seats = st.seats;
    for (const k of ['pins', 'asks', 'worklog', 'notes', 'turns']) if (Array.isArray(st[k])) this[k] = st[k];
    if (Array.isArray(st.proposals)) {
      this.proposals = st.proposals;
      this.propState = new Map(st.proposals.map((p) => [p.seq, p.state]));
    }
    // overlay reduced states on the raw log
    for (const list of [this.pins, this.asks, this.worklog, this.notes]) for (const e of list) {
      const raw = this.bySeq.get(e.seq);
      if (raw) raw.state = e.state;
    }
    if (st.lenses_rev != null && this.lenses.rev != null && st.lenses_rev !== this.lenses.rev) refreshLenses();
    this.emit('seats'); this.emit('board'); this.emit('entries');
  },
  addEntries(list) {
    let added = 0;
    for (const e of list) {
      if (!e || typeof e.seq !== 'number') continue;
      if (this.bySeq.has(e.seq)) { Object.assign(this.bySeq.get(e.seq), e); continue; }
      this.bySeq.set(e.seq, e); this.entries.push(e); added++;
      this.seq = Math.max(this.seq, e.seq);
      const tid = e.data && e.data.turn;
      if (tid && e.kind === 'msg' && e.from !== 'you') { this.doneTurns.add(tid); this.live.delete(tid); }
    }
    if (added) { this.entries.sort((a, b) => a.seq - b.seq); this.emit('entries'); }
  },
};
window.__HB_STORE = store; // for the --shot self-test driver

/* ---------------------------------------------------------------- data flow */
const refreshState = debounce(async () => {
  try { store.applyState(await store.api.state()); }
  catch (e) { toast(`刷新状态失败：${e.message}`); }
}, 120);
async function refreshTargets() {
  try { store.targets = await store.api.targets(); store.emit('targets'); } catch (e) { toast(`读取舞台目标失败：${e.message}`); }
}
async function refreshLenses() {
  try { const r = await store.api.lenses(); store.lenses = { rev: r.rev, list: r.lenses }; store.emit('lenses'); } catch (e) { toast(`读取插件注册表失败：${e.message}`); }
}
async function refreshSteps() {
  try { store.steps = (await store.api.steps(-1)).sort((a, b) => a.n - b.n); store.emit('steps'); } catch (e) { toast(`读取时间轴失败：${e.message}`); }
}
store.refreshState = refreshState;
store.refreshTargets = refreshTargets;

function onTurnEvent(d) {
  if (!d || !d.turn || store.doneTurns.has(d.turn)) return;
  let t = store.live.get(d.turn);
  if (!t) { t = { id: d.turn, seat: d.seat, started: Date.now(), thinking: '', text: '', tools: [], files: [], usage: null, ended: false }; store.live.set(d.turn, t); }
  switch (d.ev) {
    case 'start': break;
    case 'thinking': t.thinking += d.text || ''; break;
    case 'text': t.text += d.text || ''; break;
    case 'tool': {
      const name = d.data?.tool || d.data?.name || String(d.text || 'tool').split(/\s/)[0];
      const input = d.data?.input ?? String(d.text || '').slice(name.length).trim();
      t.tools.push({ name, input, id: d.data?.id ?? null, done: false });
      break;
    }
    case 'tool_end': {
      const id = d.data?.id;
      const open = (id != null && t.tools.find((x) => x.id === id && !x.done)) || [...t.tools].reverse().find((x) => !x.done);
      if (open) { open.done = true; open.ok = !d.data?.is_error && d.data?.ok !== false; }
      break;
    }
    case 'file': t.files.push(d.data?.path || d.text); break;
    case 'usage': t.usage = d.data || null; break;
    case 'end':
      t.ended = true; t.status = d.data?.status || d.text || 'done'; refreshState();
      // the reply entry normally retires the block; if none comes (killed, crashed) don't leave it forever
      setTimeout(() => { if (store.live.get(d.turn) === t) { store.live.delete(d.turn); store.emit('live', t); } }, 30000);
      break;
    default: break;
  }
  store.emit('live', t);
  if (d.ev === 'start' || d.ev === 'end') store.emit('seats');
}

function wireEvents() {
  const api = store.api;
  api.on((type, data) => {
    switch (type) {
      case 'entry': store.addEntries([data]); refreshState(); break;
      case 'turn': onTurnEvent(data); break;
      case 'step':
        if (data && typeof data.n === 'number') {
          if (!store.steps.some((s) => s.n === data.n)) store.steps.push(data);
          store.steps.sort((a, b) => a.n - b.n);
          store.emit('steps', data);
          refreshTargets();
        } else refreshSteps();
        break;
      case 'seats':
        if (Array.isArray(data)) { store.seats = data; store.emit('seats'); } else if (data && Array.isArray(data.seats)) { store.seats = data.seats; store.emit('seats'); } else refreshState();
        break;
      case 'lenses': refreshLenses(); break;
      case '_conn': store.emit('conn', data.connected); break;
      case '_reconnect': refreshState(); refreshSteps(); break;
      default: break;
    }
  });
}

/* ---------------------------------------------------------------- top bar */
function topbar() {
  const conn = h('span.conn', { title: '实时通道' });
  const seqEl = h('span.top-seq.mono');
  const title = h('span.top-title');
  const cwd = h('span.top-cwd.mono');
  const themeBtn = h('button.top-btn', { title: '切换深/浅主题', onclick: () => setTheme(document.documentElement.dataset.theme === 'light' ? 'dark' : 'light') });
  const kitBtn = h('button.top-btn', { title: '《全员 Harness 特征档案》kit/harnesses.md', onclick: openKit }, '特征档案');
  const bar = h('header.topbar',
    h('div.brand', h('span.brand-mark'), h('span.brand-name', 'harness', h('i', '·'), 'board')),
    h('div.top-session', title, cwd),
    h('div.top-right',
      store.api.mode === 'fixture' ? h('span.fixture-tag.mono', { title: '离线演示：数据来自 ui/dev/fixtures，写操作只改内存' }, `fixture:${store.api.fixtureName}`) : null,
      seqEl, conn, kitBtn, themeBtn));
  const paint = () => {
    const s = store.session || {};
    title.textContent = s.title || s.id || '未命名会话';
    cwd.textContent = s.cwd || '';
    cwd.title = (s.roots || []).join('\n');
    seqEl.textContent = `seq ${store.seq}`;
    themeBtn.textContent = document.documentElement.dataset.theme === 'light' ? '深色' : '浅色';
  };
  const paintConn = (ok) => { conn.classList.toggle('off', !ok); conn.textContent = ok ? '实时' : '重连中'; };
  store.on('seats', paint); store.on('entries', paint); store.on('theme', paint);
  store.on('conn', paintConn);
  paint(); paintConn(store.api.connected !== false);
  return bar;
}

async function openKit() {
  const name = 'harnesses.md';
  const ta = h('textarea.kit-text', { spellcheck: false, placeholder: '载入中…' });
  const status = h('span.muted', '');
  const save = h('button.btn.primary', { onclick: async () => {
    save.disabled = true;
    const r = await guard(store.api.kitPut(name, ta.value), '已保存 kit/harnesses.md');
    save.disabled = false;
    if (r !== undefined) { status.textContent = `已保存 · ${ta.value.length} 字`; dirty = false; }
  } }, '保存');
  let dirty = false;
  ta.addEventListener('input', () => { dirty = true; status.textContent = '未保存'; });
  ta.addEventListener('keydown', (e) => { if (e.key === 's' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); save.click(); } });
  modal('全员 Harness 特征档案 · kit/harnesses.md', [
    h('p.modal-hint', '每个席位新租约时可通过 mounts 原文带入。这里写各家 harness 的脾气、强项与坑。Ctrl+S 保存。'),
    ta,
    h('div.modal-foot', status, h('span.grow'), save),
  ], { wide: true, onClose: () => { if (dirty) toast('档案有未保存的修改已丢弃', 'warn'); } });
  try { ta.value = await store.api.kitGet(name); ta.placeholder = '（空）'; status.textContent = `${ta.value.length} 字`; }
  catch (e) { status.textContent = `读取失败：${e.message}`; ta.placeholder = ''; }
  ta.focus();
}

/* ---------------------------------------------------------------- session picker (live mode, no ?session=) */
async function pickSession(api) {
  let list = [];
  try { list = await api.sessions(); } catch (e) { toast(e.message); }
  if (list.length === 1 && !params.has('pick')) return list[0].id || list[0];
  return new Promise((resolve) => {
    const title = h('input', { placeholder: '会话标题' });
    const cwd = h('input.mono', { placeholder: '工作目录（绝对路径），也是默认 root' });
    const items = list.map((s) => {
      const sid = s.id || s;
      return h('button.session-item', { onclick: () => resolve(sid) },
        h('b', s.title || sid), h('span.mono.muted', sid), h('span.mono.muted', s.cwd || ''));
    });
    const create = h('button.btn.primary', { onclick: async () => {
      if (!cwd.value.trim()) { toast('请填写工作目录'); return; }
      const r = await guard(api.createSession({ title: title.value.trim() || undefined, cwd: cwd.value.trim(), roots: [cwd.value.trim()] }));
      if (r) resolve(r.id || r.session?.id);
    } }, '新建会话');
    const el = h('div.picker',
      h('div.picker-box',
        h('div.brand.big', h('span.brand-mark'), h('span.brand-name', 'harness', h('i', '·'), 'board')),
        items.length ? h('div.picker-sec', h('div.sec-label', '已有会话'), items) : h('p.muted', '还没有会话。'),
        h('div.picker-sec', h('div.sec-label', '新建'), title, cwd, h('div.row-end', create))));
    document.body.append(el);
    const done = resolve;
    resolve = (sid) => { el.remove(); done(sid); };
  });
}

/* ---------------------------------------------------------------- boot */
async function boot() {
  let api;
  try { api = await createApi(params); }
  catch (e) { fatal(e.message); return; }
  store.api = api;
  if (api.mode === 'live' && !api.sid) {
    const sid = await pickSession(api);
    api.sid = sid;
    params.set('session', sid);
    history.replaceState(null, '', `${location.pathname}?${params}`);
  }

  try {
    const [st, log, steps, targets, lenses, adapters] = await Promise.all([api.state(), api.log(0), api.steps(-1), api.targets(), api.lenses(),
      api.adapters().catch(() => ({}))]);
    store.adapters = adapters;
    store.addEntries(log);
    store.applyState(st);
    store.steps = steps.sort((a, b) => a.n - b.n);
    store.targets = targets;
    store.lenses = { rev: lenses.rev, list: lenses.lenses };
  } catch (e) { fatal(`载入会话失败：${e.message}`); return; }

  const seatParam = params.get('seat');
  store.selectedSeat = (seatParam && store.seat(seatParam) ? seatParam : null) || store.lead;

  const app = $('#app');
  fill(app, 
    topbar(),
    h('main.cols',
      h('section.col.col-left#col-left'),
      h('section.col.col-board#col-board'),
      h('section.col.col-stage#col-stage')));
  initLeft($('#col-left'), store);
  initBoard($('#col-board'), store);
  initStage($('#col-stage'), store);

  // Backfill streams of turns already running when we arrived.
  for (const t of store.turns.filter((x) => x.status === 'running')) {
    api.turnLive(t.id, 0).then((evs) => { for (const ev of evs) onTurnEvent({ turn: t.id, seat: t.seat, ...ev }); }).catch(() => {});
  }

  wireEvents();
  api.connect(store.seq);
  document.title = `${store.session?.title || store.session?.id || 'harness-board'} · harness-board`;
}

function fatal(msg) {
  console.error('[boot]', msg);
  $('#app').replaceChildren(h('div.fatal', h('div.fatal-box', h('b', '工作台无法启动'), h('p', msg),
    h('button.btn', { onclick: () => location.reload() }, '重试'))));
  window.__HB_READY = { ok: false, lens: null, step: null, error: msg };
}

window.addEventListener('error', (e) => toast(`界面错误：${e.message}`));
window.addEventListener('unhandledrejection', (e) => toast(`界面错误：${e.reason?.message || e.reason}`));
boot();
