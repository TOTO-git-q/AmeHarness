// Client-side mirror of one session. Holds no business state of its own: everything is re-read from the kernel
// (state, log, steps, targets, lenses, topology) and SSE only tells us *when* to re-read or appends to what we have.
import { Api } from './api.js';
import { Bus, debounce, HUMAN, assignSeatColors, splitMarkers, openFence, isCloseFence } from './util.js';

const BUSY = new Set(['queued', 'starting', 'running', 'settling', 'waiting_workspace']);

function inFlight(state) {
  return new Set(state.inflight_turns ?? (state.turns || []).filter((t) => BUSY.has(t.status)).map((t) => t.id));
}

function loadSavedDrafts() {
  try {
    const raw = typeof sessionStorage !== 'undefined' ? sessionStorage.getItem('hb:drafts') : null;
    if (raw) return new Map(Object.entries(JSON.parse(raw) || {}));
  } catch {}
  return new Map();
}

export class Store extends Bus {
  constructor(sid, params) {
    super();
    this.api = new Api(sid);
    this.sid = sid;
    this.params = params;
    this.state = null;
    this.entries = [];
    this.steps = [];
    this.targets = [];
    this.lenses = { rev: null, list: [] };
    this.adapters = {};
    this.topology = { root: null, seats: [], edges: [], artifacts: [] };
    this.live = new Map(); // tid -> {id, seat, events[], text, thinking, tools[], status, currentAction, lastEventAt, stall, protocolError, trigger_from}
    this.sessions = [];
    this.approvals = [];
    this.projects = [];
    this.quotas = [];
    this.heartbeat = null;
    this.subtasks = { tasks: [], events: [], lastSeq: 0, conflicts: [] };
    this.browser = null;
    this._drafts = loadSavedDrafts();
    this.ready = false;
    this._refreshState = debounce(() => this.refreshState(), 120);
    this._refreshTargets = debounce(() => this.refreshTargets(), 300);
  }

  getDraft(seatId = this.root, sid = this.sid) {
    return this._drafts.get(`${sid || ''}::${seatId || ''}`) || '';
  }
  setDraft(seatId, text, sid = this.sid) {
    const k = `${sid || ''}::${seatId || ''}`;
    if (text) this._drafts.set(k, String(text));
    else this._drafts.delete(k);
    try {
      if (typeof sessionStorage !== 'undefined') sessionStorage.setItem('hb:drafts', JSON.stringify(Object.fromEntries(this._drafts)));
    } catch {}
  }

  /* ------------------------------------------------------------ derived getters */
  get session() { return this.state?.session || {}; }
  get seats() { return this.state?.seats || []; }
  seat(id) { return this.seats.find((s) => s.id === id) || null; }
  get root() { return this.topology.root || this.session.lead || this.seats[0]?.id || null; }
  get archived() { return this.session.status === 'archived'; }
  label(id) { if (id === HUMAN) return HUMAN; const s = this.seat(id); return s ? s.label || s.id : id; }
  turnById(tid) { return (this.state?.turns || []).find((t) => t.id === tid) || null; }
  topoSeat(id) { return this.topology.seats.find((s) => s.id === id) || null; }
  /** The reply markers this kernel extracts into entries of their own (data: defaults / session), for display. */
  get markerNames() { return [...(this.state?.markers || []), ...(this.state?.act_markers || [])]; }
  /** What a bubble shows: a person's words exactly as written; a seat's text without the marker lines that became
   *  separate entries. */
  shown(text, from) {
    const source = String(text ?? '');
    if (from === HUMAN) return source;
    const names = this.markerNames, acts = this.state?.act_markers || [];
    if (!acts.length) return splitMarkers(source, names).body;
    const body = [];
    let fence = null, actStart = -1;
    for (const line of source.split(/\r?\n/)) {
      if (!fence) {
        const f = openFence(line);
        if (f) {
          fence = f;
          if (acts.includes(f.info)) actStart = body.length;
          body.push(line);
          continue;
        }
      } else {
        if (isCloseFence(line, fence)) {
          fence = null;
          if (actStart >= 0) {
            body.length = actStart;
            actStart = -1;
            continue;
          }
        }
        body.push(line);
        continue;
      }
      if (/^[ \t]{0,3}(?:[-*+>]\s+)?\[/.test(line) && splitMarkers(line, names).markers.length) continue;
      if (line === '' && body.length && body[body.length - 1] === '') continue;
      body.push(line);
    }
    const joined = body.join('\n');
    return fence ? joined.replace(/^\s+/, '') : joined.trim();
  }

  /* ------------------------------------------------------------ boot */
  async boot() {
    const gen = (this._bootGen = (this._bootGen || 0) + 1);
    const sid = this.sid;
    await this.api.health().catch(() => null);
    const [st, entries, steps, lenses, adapters, targets, topo, approvals, projects, quotas, subtasks, subConflicts, hb, browser] = await Promise.all([
      this.api.state(), this.api.logAll(0), this.api.steps(), this.api.lenses(), this.api.adapters(),
      this.api.targets().catch(() => []),
      this.api.caps.topology === false ? Promise.resolve(null) : this.api.topology(sid).catch(() => null),
      this.api.approvals('pending').catch(() => []),
      this.api.projects().catch(() => []),
      this.api.quotas(false).catch(() => null),
      this.api.subtasks().catch(() => []),
      this.api.subtaskConflicts().catch(() => []),
      this.api.heartbeat(false).catch(() => null),
      this.api.browserStatus().catch(() => null),
    ]);
    if (gen !== this._bootGen || this.sid !== sid) return;
    this.state = st; this.entries = entries; this.steps = steps;
    assignSeatColors((st.seats || []).map((x) => x.id));
    this.lenses = { rev: lenses.rev, list: lenses.lenses }; this.adapters = adapters;
    this.api.lastSeq = entries.length ? entries[entries.length - 1].seq : st.seq || 0;
    this.targets = targets || [];
    this.topology = topo || await this.api.topology(sid, { state: st, steps }).catch(() => this.topology);
    this.approvals = approvals || [];
    this.projects = projects || [];
    if (Array.isArray(quotas)) this.quotas = quotas;
    this.subtasks = { ...this.subtasks, tasks: subtasks || [], conflicts: subConflicts || [] };
    this.heartbeat = hb || null;
    this.browser = browser || null;
    // replay in-flight turns so a reload mid-turn shows the stream so far
    const inflight = inFlight(st);
    for (const t of st.turns || []) if (inflight.has(t.id)) await this.replayTurn(t);
    if (gen !== this._bootGen || this.sid !== sid) return;
    if (!this._apiBound) {
      this._apiBound = true;
      this.api.on((type, data) => this.onEvent(type, data));
    }
    this.api.connect();
    this.ready = true;
    this._catchUp = false;
    this.refreshSessions();
  }
  async switchSession(newSid) {
    if (!newSid || newSid === this.sid) return false;
    this.api.close();
    this._stateGen = (this._stateGen || 0) + 1;
    const prevCaps = { ...this.api.caps };
    const prevHub = this.api.hub;
    this.sid = newSid;
    this.api = new Api(newSid);
    this.api.hub = prevHub;
    this.api.caps = prevCaps;
    this._apiBound = false;
    this.live.clear();
    this.entries = [];
    this.steps = [];
    this.targets = [];
    this.state = null;
    this.approvals = [];
    this.projects = [];
    this.heartbeat = null;
    this.subtasks = { tasks: [], events: [], lastSeq: 0, conflicts: [] };
    this.topology = { root: null, seats: [], edges: [], artifacts: [] };
    if (typeof history !== 'undefined' && typeof location !== 'undefined') {
      const u = new URL(location.href);
      u.searchParams.set('session', newSid);
      u.searchParams.delete('open');
      history.replaceState(null, '', u.toString());
    }
    await this.boot();
    this.emit('session-switched', newSid);
    this.emit('entries');
    this.emit('steps', null);
    this.emit('targets');
    this.emit('state');
    this.emit('v2');
    return true;
  }
  /** Bring a turn's live record up to date from the kernel's own event file: only events after the last one we
   *  hold are fetched, so it is safe to call again and again. */
  async replayTurn(t) {
    const L = this.liveFor(t.id, t.seat, t);
    const evs = await this.api.turnLive(t.id, L.lastI).catch(() => []);
    let changed = false;
    for (const ev of evs) changed = this.applyLive(L, ev) || changed;
    if (changed) this.emit('live', L, null);
    return L;
  }
  /** A live record whose turn is over leaves the stream a moment later (once: `end` may be learnt from the event
   *  itself, from a replay, or from the turn's final status after a reconnect). */
  endLive(L, status) {
    if (status) L.status = status;
    if (L._ending) return;
    L._ending = true;
    setTimeout(() => { if (this.live.get(L.id) === L) this.live.delete(L.id); this.emit('live', L, null); }, 1500);
  }
  liveFor(tid, seat, meta) {
    let L = this.live.get(tid);
    if (!L) {
      L = { id: tid, seat, events: [], text: '', error: '', thinking: '', tools: [], status: 'running',
        currentAction: '', lastEventAt: Date.now(), stall: null, protocolError: '',
        trigger_from: meta?.trigger_from ?? null, trigger: meta?.trigger ?? null,
        reply_to: meta?.reply_to ?? null, started: meta?.started || new Date().toISOString(), lastI: 0 };
      this.live.set(tid, L);
    }
    if (meta) { L.trigger_from = meta.trigger_from ?? L.trigger_from; L.trigger = meta.trigger ?? L.trigger; L.reply_to = meta.reply_to ?? L.reply_to; }
    return L;
  }
  applyLive(L, ev) {
    if (ev.i && ev.i <= L.lastI) return false;
    if (ev.i) L.lastI = ev.i;
    L.events.push(ev);
    L.lastEventAt = ev.ts ? (Date.parse(ev.ts) || Date.now()) : Date.now();
    const d = ev.data || {};
    switch (ev.ev) {
      // a streamed delta continues the same paragraph; a whole line gets one break; a whole block gets a blank line
      case 'thinking':
        L.currentAction = L.currentAction || '思考中';
        if (d.delta) L.thinking += ev.text || '';
        else L.thinking += (L.thinking && !L.thinking.endsWith('\n') ? '\n' : '') + (ev.text || '');
        break;
      case 'text':
        if (!d.kernel && !d.error) {
          L.stall = null;
          if (d.delta) L.text += (ev.text || '');
          else if (d.line) L.text += (L.text ? '\n' : '') + (ev.text || '');
          else L.text += (L.text && !L.text.endsWith('\n') ? '\n\n' : '') + (ev.text || '');
        } else if (d.error && ev.text) {
          L.error = (L.error ? L.error + '\n' : '') + ev.text;
        }
        break;
      case 'tool':
        L.stall = null;
        L.currentAction = d.name || d.tool || ev.text || '工具';
        L.tools.push({ id: d.id ?? L.tools.length, name: d.name || d.tool || '', text: ev.text || '', done: false });
        break;
      case 'tool_end': {
        const t = L.tools.find((x) => x.id === d.id && !x.done) || L.tools.find((x) => !x.done);
        if (t) t.done = true;
        break;
      }
      case 'wait':
        L.status = d.status || 'queued';
        L.waiting_on = d.waiting_on || d;
        L.currentAction = '排队中';
        break;
      case 'waiting_workspace':
        L.status = 'waiting_workspace';
        L.waiting_on = d.waiting_on || d;
        L.currentAction = '等待工作区锁';
        break;
      case 'stall_warning':
        L.stall = { ...d, text: ev.text || d.reason || '长时间无新事件', ts: ev.ts };
        break;
      case 'protocol_error':
        L.protocolError = ev.text || d.reason || '协议解析错误';
        break;
      case 'inject': (L.injected ||= []).push(d.seq); break;
      case 'start':
        L.status = 'running';
        L.stall = null;
        L.currentAction = '启动中';
        break;
      case 'end':
        L.status = d.status || ev.text || 'done';
        L.ended = ev.ts;
        L.currentAction = '';
        break;
      default: break;
    }
    return true;
  }

  /* ------------------------------------------------------------ SSE */
  onEvent(type, data) {
    switch (type) {
      case 'entry':
        if (data && !this.entries.some((e) => e.seq === data.seq)) { this.entries.push(data); this.emit('entry', data); }
        this._refreshState();
        break;
      case 'turn': {
        if (!data || !data.turn) break;
        const L = this.liveFor(data.turn, data.seat);
        if (this.applyLive(L, data)) this.emit('live', L, data);
        if (['start', 'end', 'wait', 'waiting_workspace', 'stall_warning', 'protocol_error'].includes(data.ev)) this._refreshState();
        if (data.ev === 'end') this.endLive(L);
        break;
      }
      case 'step':
        if (data && !this.steps.some((s) => s.n === data.n)) { this.steps.push(data); this.steps.sort((a, b) => a.n - b.n); }
        this.emit('steps', data);
        this._refreshTargets();
        this._refreshState();
        break;
      case 'seats': case 'session': case 'topology': this._refreshState(); break;
      case 'approval': this.refreshApprovals(); break;
      case 'subtask': this.refreshSubtasks(); break;
      case 'lenses': this.refreshLenses(); break; // re-read with ?session= so session-private lenses merge in
      case '_conn': this.emit('conn', data.connected); break;
      case '_reconnect': this.refreshAll(); break;
      default: break;
    }
  }
  /** After a reconnect: fetch what was missed — entries after the last one held, in pages until none are left, merged
   *  into what is already here (never a re-read capped at some first N) — then converge everything else. */
  async refreshAll() {
    this._catchUp = true;
    try {
      const since = this.entries.length ? this.entries[this.entries.length - 1].seq : 0;
      const [more, steps] = await Promise.all([this.api.logAll(since), this.api.steps()]);
      const have = new Set(this.entries.map((e) => e.seq));
      for (const e of more) if (!have.has(e.seq)) this.entries.push(e);
      this.entries.sort((a, b) => a.seq - b.seq);
      this.steps = steps;
      if (this.entries.length) this.api.lastSeq = Math.max(this.api.lastSeq, this.entries[this.entries.length - 1].seq);
    } catch (e) { console.warn('[store] catch-up', e); } // keep what is shown; the next reconnect tries again
    this.emit('entries');
    this.emit('steps', null);
    await this.refreshState();
    await this.refreshTargets();
  }
  async refreshState() {
    const gen = (this._stateGen = (this._stateGen || 0) + 1);
    const sid = this.sid;
    try {
      const catchUp = !!this._catchUp;
      this._catchUp = false;
      const canTopo = this.api.caps.topology !== false;
      const [st, topoPre, approvals, projects] = await Promise.all([
        this.api.state(),
        canTopo ? this.api.topology(sid).catch(() => null) : Promise.resolve(null),
        this.api.approvals('pending').catch(() => null),
        this.api.projects().catch(() => null),
      ]);
      if (gen !== this._stateGen || this.sid !== sid) return;
      this.state = st;
      if (Array.isArray(approvals)) this.approvals = approvals;
      if (Array.isArray(projects)) this.projects = projects;
      assignSeatColors((st.seats || []).map((x) => x.id));
      const byId = new Map((st.turns || []).map((t) => [t.id, t]));
      const inflight = inFlight(st);
      for (const t of st.turns || []) {
        const L = this.live.get(t.id);
        if (L) { L.trigger_from = t.trigger_from ?? L.trigger_from; L.trigger = t.trigger ?? L.trigger; L.reply_to = t.reply_to ?? L.reply_to; }
        // a turn in flight we hold nothing for — or, after a gap in the stream, any turn in flight: replay what we miss
        if (inflight.has(t.id) && (!L || catchUp)) await this.replayTurn(t);
        if (gen !== this._stateGen || this.sid !== sid) return;
      }
      // a live record whose turn the kernel already holds as finished (its `end` passed while we were not listening)
      // is settled from the turn itself, so no bubble stays "running" for ever
      for (const L of [...this.live.values()]) {
        if (!BUSY.has(L.status)) { this.endLive(L); continue; }
        let t = byId.get(L.id);
        if (!t && catchUp) t = await this.api.turn(L.id).catch(() => null);
        if (gen !== this._stateGen || this.sid !== sid) return;
        if (t?.status && (st.inflight_turns ? !inflight.has(t.id) : !BUSY.has(t.status))) {
          this.endLive(L, t.status);
          this.emit('live', L, null);
        }
      }
      const topo = topoPre || await this.api.topology(sid, { state: st, steps: this.steps });
      if (gen !== this._stateGen || this.sid !== sid) return;
      this.topology = topo;
      this.emit('state');
    } catch (e) { console.warn('[store] state', e); }
  }
  async refreshApprovals() {
    const sid = this.sid;
    const rows = await this.api.approvals('pending').catch(() => null);
    if (sid !== this.sid || !Array.isArray(rows)) return;
    this.approvals = rows;
    this.emit('approvals');
    this.emit('v2');
  }
  async refreshSubtasks() {
    const sid = this.sid;
    const [tasks, events, conflicts] = await Promise.all([
      this.api.subtasks().catch(() => null),
      this.api.subtaskEvents(this.subtasks.lastSeq || 0).catch(() => []),
      this.api.subtaskConflicts().catch(() => null),
    ]);
    if (sid !== this.sid) return;
    const curEvents = this.subtasks.events || [];
    const seen = new Set(curEvents.map((e) => e.hub_seq));
    for (const ev of events || []) if (!seen.has(ev.hub_seq)) curEvents.push(ev);
    const lastSeq = curEvents.length ? curEvents[curEvents.length - 1].hub_seq : (this.subtasks.lastSeq || 0);
    this.subtasks = {
      tasks: Array.isArray(tasks) ? tasks : this.subtasks.tasks,
      events: curEvents.slice(-200),
      lastSeq,
      conflicts: Array.isArray(conflicts) ? conflicts : this.subtasks.conflicts,
    };
    this.emit('subtasks');
    this.emit('v2');
  }
  async refreshQuotas(refresh = false) {
    const rows = await this.api.quotas(refresh).catch(() => null);
    if (Array.isArray(rows)) { this.quotas = rows; this.emit('quotas'); this.emit('v2'); }
    return this.quotas;
  }
  async refreshBrowser() {
    const b = await this.api.browserStatus().catch(() => null);
    if (b) { this.browser = b; this.emit('browser'); this.emit('v2'); }
    return this.browser;
  }
  async refreshTargets() {
    this.targets = await this.api.targets().catch(() => this.targets);
    this.emit('targets');
  }
  async refreshLenses() {
    const r = await this.api.lenses().catch(() => null);
    if (!r) return;
    this.lenses = { rev: r.rev, list: r.lenses };
    this.emit('lenses');
  }
  async refreshSessions() {
    this.sessions = await this.api.sessions().catch(() => this.sessions);
    this.emit('sessions');
  }
}
