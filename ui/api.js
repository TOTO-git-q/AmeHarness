// AmeHarness workbench · the ONLY module that talks to the kernel (ARCHITECTURE.md §4 / §8).
// Every call is a plain contract call. Missing endpoints (404) and missing fields degrade quietly: the caller gets
// `null` / an empty shape and simply draws less. The /topology fallback reducer below is a permanent path, not a stub.
import { HUMAN, samePath, basename, tsMs, IN_FLIGHT } from './util.js';

const J = 'application/json';
// The kernel writes this process's handshake token into the top-level page only. It is taken into this module's
// closure and its tag removed at once, so nothing that can merely read this document later (an embedded page or
// game, same origin or not) finds it there. Every write this module sends carries it.
const TOKEN = (() => {
  if (typeof document === 'undefined') return '';
  const m = document.querySelector('meta[name="hb-token"]');
  const v = m ? m.getAttribute('content') || '' : '';
  if (m) m.remove();
  return v;
})();
function list(r, ...keys) {
  if (Array.isArray(r)) return r;
  if (!r || typeof r !== 'object') return [];
  for (const k of keys) if (Array.isArray(r[k])) return r[k];
  return [];
}
export class ApiError extends Error {
  constructor(msg, status, body) { super(msg); this.status = status; this.body = body; }
}

export class Api {
  constructor(sid) {
    this.sid = sid || null;
    this.lastSeq = 0;
    this.caps = {}; // endpoint -> false once it answered 404 (so we stop asking)
    this._listeners = new Set();
    this._es = null; this._retry = 0; this._closed = true;
    this.connected = false;
    this.hub = null;
  }
  get root() { return `/api/sessions/${encodeURIComponent(this.sid)}`; }

  async _req(method, url, body, { raw = false, quiet404 = false, headers = {} } = {}) {
    const init = { method, headers: { ...headers }, cache: 'no-store' };
    if (TOKEN && method !== 'GET') init.headers['X-HB-Token'] = TOKEN;
    if (body !== undefined) {
      if (raw) { init.body = body; }
      else { init.body = JSON.stringify(body); init.headers['Content-Type'] = J; }
    }
    let res;
    try { res = await fetch(url, init); } catch (e) { throw new ApiError(String(e.message || e), 0); }
    const ct = res.headers.get('content-type') || '';
    const data = ct.includes('json') ? await res.json().catch(() => null) : await res.text();
    if (!res.ok || (data && typeof data === 'object' && data.ok === false)) {
      const msg = (data && data.error) || (typeof data === 'string' && data.slice(0, 200)) || res.statusText;
      const err = new ApiError(msg, res.status, data);
      if (quiet404 && res.status === 404) return null;
      // a write refused for the handshake token means this page outlived the server's token (another data folder,
      // an old server): the page re-fetches itself; whoever listens saves unsent text first (chat.js)
      if (res.status === 403 && /handshake token/i.test(msg)) window.dispatchEvent(new CustomEvent('hb:stale-token'));
      throw err;
    }
    return data;
  }
  _s(method, path, body, opt) { return this._req(method, this.root + path, body, opt); }
  /** Call an endpoint that may not exist yet in this kernel; remembers a 404 so the UI stops drawing it. */
  async _opt(cap, method, url, body) {
    if (this.caps[cap] === false) return null;
    try {
      const r = await this._req(method, url, body);
      this.caps[cap] = true;
      return r;
    } catch (e) {
      if (e.status === 404 && /not found/i.test(e.message)) { this.caps[cap] = false; return null; }
      throw e;
    }
  }

  /* ------------------------------------------------------------ global */
  async health() { const r = await this._req('GET', '/api/health'); this.hub = r && r.hub ? String(r.hub).replace(/\\/g, '/') : null; return r; }
  async hubInfo({ drives = true } = {}) { return this._opt('hub', 'GET', drives ? '/api/hub' : '/api/hub?drives=0'); }
  async setHub(hub_dir, migrate = false) {
    const r = await this._req('POST', '/api/hub', { hub_dir, migrate: !!migrate });
    if (r && r.hub) this.hub = String(r.hub).replace(/\\/g, '/');
    return r;
  }
  async kitIndex() { return this._opt('kitIndex', 'GET', '/api/kit'); }
  async sessions() { return list(await this._req('GET', '/api/sessions'), 'sessions'); }
  async createSession(body) { const r = await this._req('POST', '/api/sessions', body); return r.session || r; }
  archive(sid, stop = false) { return this._req('POST', `/api/sessions/${encodeURIComponent(sid)}/archive`, stop ? { stop: true } : {}); }
  unarchive(sid) { return this._req('POST', `/api/sessions/${encodeURIComponent(sid)}/unarchive`, {}); }
  destroy(sid) { return this._req('DELETE', `/api/sessions/${encodeURIComponent(sid)}?confirm=${encodeURIComponent(sid)}`); }
  async lenses() {
    const q = this.sid ? `?session=${encodeURIComponent(this.sid)}` : '';
    const r = await this._req('GET', '/api/lenses' + q);
    return { rev: r.rev ?? null, lenses: list(r, 'lenses') };
  }
  async adapters(refresh = false) { const r = await this._req('GET', refresh ? '/api/adapters?refresh=1' : '/api/adapters').catch(() => null); return (r && r.adapters) || {}; }
  async providers() { return list(await this._req('GET', '/api/providers'), 'providers'); }
  saveProvider(id, body) { return this._req('PUT', `/api/providers/${encodeURIComponent(id)}`, body); }
  clearProvider(id) { return this._req('DELETE', `/api/providers/${encodeURIComponent(id)}`); }
  testProvider(id, body = {}) { return this._req('POST', `/api/providers/${encodeURIComponent(id)}/test`, body); }
  async kitGet(name) { const r = await this._req('GET', `/api/kit/${encodeURIComponent(name)}`); return typeof r === 'string' ? r : r?.text ?? ''; }
  kitPut(name, text) { return this._req('PUT', `/api/kit/${encodeURIComponent(name)}`, { text }); }

  /* ------------------------------------------------------------ session reads */
  async state(sid = this.sid) { const r = await this._req('GET', `/api/sessions/${encodeURIComponent(sid)}/state`); return r.state && !r.seats ? r.state : r; }
  /** Where the session stands for the person, in one answer; `after` (a board seq) is where they started watching. */
  standing(after = null) { return this._s('GET', `/standing${after == null ? '' : `?after=${after}`}`); }
  async log(after = 0, limit = 5000) { return list(await this._s('GET', `/log?after=${after}&limit=${limit}`), 'entries'); }
  /** Every entry after `after`, page by page — however long the log is, none is cut off. */
  async logAll(after = 0, page = 2000) {
    const out = [];
    for (;;) {
      const rows = await this.log(after, page);
      out.push(...rows);
      if (rows.length < page) return out;
      after = rows[rows.length - 1].seq;
    }
  }
  async steps(sid = this.sid, after = -1) { return list(await this._req('GET', `/api/sessions/${encodeURIComponent(sid)}/steps?after=${after}`), 'steps'); }
  async targets() { return list(await this._s('GET', '/targets'), 'targets'); }
  /** Browse every known file (`?all=1&q=&limit=` → {targets,total}). null when this kernel has no such listing:
   *  an older kernel ignores the parameters and answers with the plain list (no `total`). */
  async targetsAll(q = '', limit = 40) {
    if (this.caps.targetsAll === false) return null;
    try {
      const r = await this._s('GET', `/targets?all=1&q=${encodeURIComponent(q)}&limit=${limit}`);
      const ok = r && !Array.isArray(r) && typeof r === 'object' && 'total' in r;
      this.caps.targetsAll = !!ok;
      return ok ? { targets: list(r, 'targets'), total: r.total } : null;
    } catch (e) { if (e.status === 404 || e.status === 400) { this.caps.targetsAll = false; return null; } throw e; }
  }
  turn(tid) { return this._s('GET', `/turns/${encodeURIComponent(tid)}`).then((r) => r.turn || r); }
  async turnLive(tid, after = 0) { return list(await this._s('GET', `/turns/${encodeURIComponent(tid)}/live?after=${after}`), 'events'); }
  resolve(path, step = 'live') { return this._s('GET', `/resolve?path=${encodeURIComponent(path)}&step=${step}`); }
  preview(seat, text) { return this._s('GET', `/seats/${encodeURIComponent(seat)}/preview?text=${encodeURIComponent(text || '')}`); }
  /** §8.9 topology; when the kernel has no /topology, reduce the same shape from state + turns + steps. */
  async topology(sid = this.sid, ctx = null) {
    const url = `/api/sessions/${encodeURIComponent(sid)}/topology`;
    if (this.caps.topology !== false) {
      try {
        const r = await this._req('GET', url);
        this.caps.topology = true;
        return normTopology(r.topology || r);
      } catch (e) {
        if (e.status !== 404) throw e;
        this.caps.topology = false;
      }
    }
    const st = ctx?.state || await this.state(sid);
    const steps = ctx?.steps || await this.steps(sid);
    return reduceTopology(st, steps);
  }

  /* ------------------------------------------------------------ session writes */
  post(entry) { return this._s('POST', '/entries', entry); }
  say(body) { return this._s('POST', '/say', body); }
  mark(body) { return this._s('POST', '/mark', body); }
  addSeat(seat) { return this._s('POST', '/seats', seat); }
  patchSeat(id, patch) { return this._s('PATCH', `/seats/${encodeURIComponent(id)}`, patch); }
  /** safe: refuse (409) while the seat's worktree holds unmerged work; force (with safe): drop it anyway. */
  deleteSeat(id, { safe = false, force = false } = {}) {
    const q = safe ? (force ? '?safe=1&force=1' : '?safe=1') : '';
    return this._s('DELETE', `/seats/${encodeURIComponent(id)}${q}`);
  }
  patchSession(patch, sid = this.sid) {
    return this._req('PATCH', `/api/sessions/${encodeURIComponent(sid)}/session`, patch);
  }
  run(id, body = {}) { return this._s('POST', `/seats/${encodeURIComponent(id)}/run`, body); }
  stop(id, turn = null) { return this._s('POST', `/seats/${encodeURIComponent(id)}/stop`, turn ? { turn } : {}); }
  /** Stop every turn in flight in this session (optionally emptying every queue too). */
  stopAll(clearQueues = false) { return this._s('POST', '/stop', { clear_queues: !!clearQueues }); }
  worktreeStatus(id) { return this._s('GET', `/seats/${encodeURIComponent(id)}/worktree`); }
  worktreeMerge(id) { return this._s('POST', `/seats/${encodeURIComponent(id)}/worktree/merge`, {}); }
  release(id, reason) { return this._s('POST', `/seats/${encodeURIComponent(id)}/release`, reason ? { reason } : {}); }
  fork(src, body) { return this._s('POST', `/seats/${encodeURIComponent(src)}/fork`, body); }
  clearQueue(id) { return this._s('DELETE', `/seats/${encodeURIComponent(id)}/queue`); }
  snapshot(label) { return this._s('POST', '/steps', label ? { label } : {}); }
  restore(n, paths) { return this._s('POST', `/steps/${n}/restore`, paths ? { paths } : {}); }
  action(act) {
    if (!act || typeof act !== 'object' || !act.path) throw new ApiError('无效的操作载荷', 400, act);
    const { method = 'POST', path, body } = act;
    return this._s(String(method).toUpperCase(), path.startsWith('/') ? path : '/' + path, body);
  }
  async quotas(refresh = false) {
    const r = await this._opt('quota', 'GET', `/api/quota${refresh ? '?refresh=1' : ''}`);
    return r ? list(r, 'quotas') : null;
  }
  async approvals(status = 'pending') {
    const q = status ? `?status=${encodeURIComponent(status)}` : '';
    const r = await this._s('GET', `/approvals${q}`, undefined, { quiet404: true });
    return r ? list(r, 'approvals') : [];
  }
  decideApproval(id, decision) { return this._s('POST', `/approvals/${encodeURIComponent(id)}/decide`, { decision }); }
  async projects() {
    const r = await this._s('GET', '/projects', undefined, { quiet404: true });
    return r ? list(r, 'projects') : [];
  }
  project(pid) { return this._s('GET', `/projects/${encodeURIComponent(pid)}`).then((r) => r.project || r); }
  createProject(body) { return this._s('POST', '/projects', body); }
  pauseProject(pid) { return this._s('POST', `/projects/${encodeURIComponent(pid)}/pause`, {}); }
  resumeProject(pid) { return this._s('POST', `/projects/${encodeURIComponent(pid)}/resume`, {}); }
  runProjectGate(pid, body) { return this._s('POST', `/projects/${encodeURIComponent(pid)}/gate/run`, body); }
  closeProject(pid, force = false) { return this._s('POST', `/projects/${encodeURIComponent(pid)}/close`, { force: !!force }); }
  async projectContinuations(pid, status = null) {
    const q = status ? `?status=${encodeURIComponent(status)}` : '';
    const r = await this._s('GET', `/projects/${encodeURIComponent(pid)}/continuations${q}`);
    return list(r, 'continuations');
  }
  cancelContinuation(cid) { return this._s('POST', `/continuations/${encodeURIComponent(cid)}/cancel`, {}); }
  heartbeat(once = false) {
    return once ? this._s('POST', '/heartbeat/once', {})
      : this._s('GET', '/heartbeat', undefined, { quiet404: true }).then((r) => (r && typeof r === 'object' && 'heartbeat' in r ? r.heartbeat : r));
  }
  runMeta(role) { return this._s('POST', `/meta/${encodeURIComponent(role)}`, {}); }
  async subtasks() {
    const r = await this._s('GET', '/subtasks', undefined, { quiet404: true });
    return r ? list(r, 'subtasks') : [];
  }
  async subtaskEvents(afterSeq = 0) {
    const r = await this._s('GET', `/subtasks/events?after_hub_seq=${encodeURIComponent(afterSeq)}`, undefined, { quiet404: true });
    return r ? list(r, 'events') : [];
  }
  async subtaskConflicts() {
    const r = await this._s('GET', '/subtasks/conflicts', undefined, { quiet404: true });
    return r ? list(r, 'conflicts') : [];
  }
  browserStatus() { return this._req('GET', '/api/browser/status', undefined, { quiet404: true }); }
  browserStart({ headless = true, url = undefined } = {}) { return this._req('POST', '/api/browser/start', url ? { headless, url } : { headless }); }
  browserVisibility(visible, url = undefined) { return this._req('POST', '/api/browser/visibility', url ? { visible: !!visible, url } : { visible: !!visible }); }
  browserTabs() { return this._req('GET', '/api/browser/tabs'); }
  browserOpenTab(url = 'https://gemini.google.com/app') { return this._req('POST', '/api/browser/tabs/open', { url }); }
  browserCloseTab(target_id) { return this._req('POST', '/api/browser/tabs/close', { target_id }); }
  browserNavigate(target_id, opts = {}) { return this._req('POST', '/api/browser/tabs/navigate', { target_id, ...opts }); }
  browserLoginStatus(target_id = null) { return this._req('GET', '/api/browser/login-status' + (target_id ? `?target_id=${encodeURIComponent(target_id)}` : '')); }
  browserViewFrame(target_id) { return this._req('GET', `/api/browser/view/frame?target_id=${encodeURIComponent(target_id)}`); }
  browserViewInput(target_id, kind, params = {}) { return this._req('POST', '/api/browser/view/input', { target_id, kind, params }); }
  browserStreamUrl(target_id) { return `/api/browser/view/stream?target_id=${encodeURIComponent(target_id)}&t=${Date.now()}`; }
  browserStop(instance_id) { return this._req('POST', '/api/browser/stop', { instance_id }); }
  browserFrame(binding_id) { return this._req('GET', `/api/browser/frame?binding_id=${encodeURIComponent(binding_id)}`); }
  browserInput(binding_id, kind, params = {}, human = true) { return this._req('POST', '/api/browser/input', { binding_id, kind, human, params }); }
  browserTakeoverBegin(binding_id) { return this._req('POST', '/api/browser/takeover/begin', { binding_id }); }
  browserTakeoverEnd(binding_id) { return this._req('POST', '/api/browser/takeover/end', { binding_id }); }
  browserTakeoverAbandon(instance_id, reason = 'operator_abandoned') { return this._req('POST', '/api/browser/takeover/abandon', { instance_id, reason }); }
  /** §8.6 upload raw bytes → {path,url,sha,size}; null when the kernel has no upload endpoint. */
  async upload(name, bytes, type = 'application/octet-stream') {
    if (this.caps.uploads === false) return null;
    try {
      const r = await this._s('POST', `/uploads?name=${encodeURIComponent(name)}`, bytes, { raw: true, headers: { 'Content-Type': type } });
      this.caps.uploads = true;
      return r.upload || r;
    } catch (e) { if (e.status === 404) { this.caps.uploads = false; return null; } throw e; }
  }

  /** File bytes at a step (`live` or n). Path-style so relative resources resolve inside lenses. */
  fsUrl(path, step = 'live', sid = this.sid) {
    const p = String(path).replace(/\\/g, '/').split('/').map((s) => encodeURIComponent(s).replace(/%3A/gi, ':')).join('/');
    return `/fs/${encodeURIComponent(sid)}/${step}/${p}`;
  }
  /** Raw files of a turn directory (prompt.md, events.jsonl, stderr.log, diff.patch): served by /fs from the session dir. */
  turnFileUrl(tid, name) {
    if (!this.hub) return null;
    return this.fsUrl(`${this.hub}/sessions/${this.sid}/turns/${tid}/${name}`, 'live');
  }
  async _fetchTurnFile(tid, name) {
    const u = this.turnFileUrl(tid, name);
    if (!u) return null;
    const r = await fetch(u, { cache: 'no-store' }).catch(() => null);
    if (!r || !r.ok) return null;
    return r.text();
  }
  async turnFile(tid, name) {
    const text = await this._fetchTurnFile(tid, name);
    if (text != null) return text;
    if (name === 'diff.patch') return this._fetchTurnFile(tid, 'candidate.patch');
    return null;
  }
  async turnPatch(tid) {
    const cand = await this._fetchTurnFile(tid, 'candidate.patch');
    if (cand != null && cand.trim()) return { text: cand, kind: 'candidate', name: 'candidate.patch' };
    const diff = await this._fetchTurnFile(tid, 'diff.patch');
    if (diff != null) return { text: diff, kind: 'diff', name: 'diff.patch' };
    if (cand != null) return { text: cand, kind: 'candidate', name: 'candidate.patch' };
    return null;
  }

  /* ------------------------------------------------------------ SSE */
  on(fn) { this._listeners.add(fn); return () => this._listeners.delete(fn); }
  _emit(type, data, id) { for (const fn of this._listeners) { try { fn(type, data, id); } catch (e) { console.warn('[api] listener', e); } } }
  _status(c) { if (this.connected !== c) { this.connected = c; this._emit('_conn', { connected: c }); } }
  connect(after) {
    if (after != null) this.lastSeq = Math.max(this.lastSeq, after);
    this._closed = false;
    this._open();
  }
  _open() {
    if (this._es) this._es.close();
    const es = new EventSource(`${this.root}/events?after=${this.lastSeq}`);
    this._es = es;
    const handle = (type) => (ev) => {
      let data = null;
      try { data = ev.data ? JSON.parse(ev.data) : null; } catch { data = ev.data; }
      if (type === 'entry' && data && typeof data.seq === 'number') {
        if (data.seq <= this.lastSeq) return; // replay overlap after a reconnect
        this.lastSeq = data.seq;
      }
      this._retry = 0; this._status(true);
      this._emit(type, data, ev.lastEventId ? Number(ev.lastEventId) : null);
    };
    for (const t of ['entry', 'turn', 'step', 'seats', 'lenses', 'session', 'topology', 'approval', 'subtask', 'project', 'browser', 'ping']) es.addEventListener(t, handle(t));
    es.onopen = () => { this._retry = 0; this._status(true); };
    es.onerror = () => {
      // We own reconnection so the resume point is always our own `after=<seq>`.
      es.close();
      if (this._es === es) this._es = null;
      this._status(false);
      if (this._closed) return;
      const wait = Math.min(8000, 400 * 2 ** this._retry++);
      setTimeout(() => { if (!this._closed && !this._es) { this._emit('_reconnect', { after: this.lastSeq }); this._open(); } }, wait);
    };
  }
  close() { this._closed = true; if (this._es) this._es.close(); this._es = null; }
}

/* ==================================================================================================================
 * Topology: normalise the kernel's §8.9 shape, or reduce the same shape from state + turns + steps.
 * Without lineage fields every seat hangs under the root. Nothing here knows what a "review" or a "fork for
 * comparison" means: shapes (fan-out, cross arcs, side branches) fall out of the data.
 * ================================================================================================================ */
export function normTopology(t) {
  t = t || {};
  return {
    root: t.root ?? null,
    auto: t.auto || null,
    seats: list(t, 'seats').map((s) => ({ queue: [], leases: [], open_asks: [], worklog_open: [], ...s })),
    edges: list(t, 'edges'),
    artifacts: list(t, 'artifacts'),
    tasks: list(t, 'tasks'),
    derived: false,
  };
}

export function reduceTopology(st, steps = []) {
  const sess = st.session || {};
  const seats = st.seats || [];
  const ids = new Set(seats.map((s) => s.id));
  const root = sess.lead && ids.has(sess.lead) ? sess.lead : seats[0]?.id ?? null;
  const turns = (st.turns || []).slice().sort((a, b) => num(a.id) - num(b.id));
  const runningBySeat = new Map();
  for (const t of turns) if (IN_FLIGHT.has(t.status)) runningBySeat.set(t.seat, t);
  const asks = st.asks || [], work = st.worklog || [];
  const outSeats = seats.map((s) => {
    const rt = (s.running_turn && turns.find((t) => t.id === s.running_turn)) || runningBySeat.get(s.id) || null;
    const parent = s.parent_seat !== undefined ? s.parent_seat
      : ids.has(s.created_by) && s.created_by !== s.id ? s.created_by
        : s.id === root ? null : root;
    const leases = (s.past_leases || []).map((l) => ({ ...l, current: false }));
    if (s.lease && s.lease.handle) leases.push({ ...s.lease, current: true });
    const queue = (s.queue || []).map((q) => (typeof q === 'object' ? q.seq : q));
    const status = rt ? (rt.status === 'queued' ? 'queued' : 'running') : s.running ? 'running' : queue.length ? 'queued' : 'idle';
    return {
      id: s.id, label: s.label || s.id, parent_seat: parent, created_by: s.created_by ?? null, spawned_by_seq: s.spawned_by_seq ?? null,
      forked_from: s.forked_from || null, created: s.created ?? null,
      status, turn_status: rt ? rt.status : null, running_turn: rt ? rt.id : null, waiting_on: rt && rt.waiting_on ? rt.waiting_on : null, queue, leases,
      open_asks: asks.filter((a) => a.from === s.id && a.state === 'open').map((a) => a.seq),
      worklog_open: work.filter((w) => w.from === s.id && w.state === 'open').map((w) => w.seq),
    };
  });
  // edges, aggregated by (kind, from, to)
  const agg = new Map();
  const edge = (kind, from, to, t, extra = {}) => {
    if (from == null || to == null || from === to) return;
    const k = `${kind}|${from}|${to}`;
    const e = agg.get(k) || { kind, from, to, count: 0, seq: null, turn: null, last_ts: null, live: false, held: false, seqs: [] };
    e.count++;
    if (t) { e.turn = t.id; e.last_ts = t.ended || t.started || e.last_ts; }
    if (extra.seq != null) { e.seq = extra.seq; e.seqs.push(extra.seq); }
    if (extra.live) e.live = true;
    if (extra.held) e.held = true;
    agg.set(k, e);
  };
  for (const s of outSeats) {
    if (s.parent_seat && ids.has(s.parent_seat)) edge('spawn', s.parent_seat, s.id, null, { seq: s.spawned_by_seq });
    if (s.forked_from && s.forked_from.seat) edge('fork', s.forked_from.seat, s.id, null, { seq: s.forked_from.seq });
  }
  for (const t of turns) {
    const from = t.trigger_from || HUMAN;
    edge('dispatch', from, t.seat, t, { seq: t.trigger, live: IN_FLIGHT.has(t.status) });
    if (!IN_FLIGHT.has(t.status) && t.reply_seq != null) {
      const sig = (t.signals || []).map(String);
      const held = sig.some((x) => x === 'relay_held' || x.startsWith('relay_paused'));
      edge('reply', t.seat, from, t, { seq: t.reply_seq, held });
    }
  }
  // a reply that later triggered the receiver un-holds the edge
  for (const e of agg.values()) {
    if (e.kind !== 'reply' || !e.held) continue;
    const resumed = turns.some((t) => t.seat === e.to && (t.trigger_from === e.from || t.trigger_from == null) && num(t.id) > num(e.turn));
    if (resumed) e.held = false;
  }
  // artifacts: every file a step touched, newest first
  const arts = new Map();
  const liveTurns = turns.filter((t) => t.status === 'running');
  for (const s of steps) {
    for (const f of s.files || []) {
      const a = arts.get(f.path) || { path: f.path, name: basename(f.path), last_step: null, last_ts: null, seats: [], live_turn: null, change: null };
      a.last_step = s.n; a.last_ts = s.ts; a.change = f.change;
      if (s.seat) {
        const r = a.seats.find((x) => x.seat === s.seat) || (a.seats.push({ seat: s.seat, steps: 0, last_step: null }), a.seats[a.seats.length - 1]);
        r.steps++; r.last_step = s.n;
      }
      arts.set(f.path, a);
    }
  }
  for (const t of liveTurns) {
    for (const n of t.steps || []) {
      const s = steps.find((x) => x.n === n);
      for (const f of s?.files || []) { const a = arts.get(f.path); if (a) a.live_turn = t.id; }
    }
  }
  const artifacts = [...arts.values()].filter((a) => a.change !== 'D').sort((a, b) => (b.last_step ?? 0) - (a.last_step ?? 0));
  return { root, auto: sess.auto || null, seats: outSeats, edges: [...agg.values()], artifacts, derived: true };
}
const num = (tid) => { const m = /(\d+)$/.exec(String(tid || '')); return m ? Number(m[1]) : 0; };
export const turnNum = num;
export { samePath, tsMs };
