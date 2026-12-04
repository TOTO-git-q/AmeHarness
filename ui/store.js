// Client-side mirror of one session. Holds no business state of its own: everything is re-read from the kernel
// (state, log, steps, targets, lenses, topology) and SSE only tells us *when* to re-read or appends to what we have.
import { Api } from './api.js';
import { Bus, debounce, HUMAN, assignSeatColors, splitMarkers, openFence, isCloseFence, IN_FLIGHT } from './util.js';


function inFlight(state) {
  return new Set(state.inflight_turns ?? (state.turns || []).filter((t) => IN_FLIGHT.has(t.status)).map((t) => t.id));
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
    this._kitIndex = null;
    this._hubInfo = null;
    this.topology = { root: null, seats: [], edges: [], artifacts: [] };
    this.live = new Map(); // tid -> {id, seat, events[], text, thinking, tools[], status, currentAction, lastEventAt, stall, protocolError, trigger_from}
    this.sessions = [];
    this.approvals = [];
    this.projects = [];
    this.standing = null; // the kernel's one-answer view for the person, plus `since`: the seq this window started at
    this.quotas = [];
    this.heartbeat = null;
    this.subtasks = { tasks: [], events: [], lastSeq: 0, conflicts: [] };
    this.browser = null;
    this._drafts = loadSavedDrafts();
    this.ready = false;
    this._switchGen = 0;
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
  /** One string that changes whenever what any seat is shown as changes (name, vendor, model, effort). A view that
   *  keeps drawn rows showing seat names puts this in the rows' key, so a rename redraws every one of them. */
  get identity() { return this.seats.map((s) => [s.id, s.label, s.harness, s.model, s.effort].join('\u0001')).join('\u0002'); }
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
    const sw = this._switchGen;
    const api = this.api;
    const sid = this.sid;
    await api.health().catch(() => null);
    const cachedAdapters = this.adapters;
    const [st, entries, steps, lenses, adapters, targets, topo, approvals, projects, quotas, subtasks, subConflicts, hb, browser, standing] = await Promise.all([
      api.state(), api.logAll(0), api.steps(), api.lenses(), Object.keys(cachedAdapters).length ? cachedAdapters : api.adapters(),
      api.targets().catch(() => []),
      api.caps.topology === false ? Promise.resolve(null) : api.topology(sid).catch(() => null),
      api.approvals('pending').catch(() => []),
      api.projects().catch(() => []),
      api.quotas(false).catch(() => null),
      api.subtasks().catch(() => []),
      api.subtaskConflicts().catch(() => []),
      api.heartbeat(false).catch(() => null),
      api.browserStatus().catch(() => null),
      api.standing().catch(() => null),
    ]);
    if (gen !== this._bootGen || sw !== this._switchGen || this.sid !== sid || this.api !== api) return;
    this.state = st; this.entries = entries; this.steps = steps;
    this.keepStanding(standing);
    assignSeatColors((st.seats || []).map((x) => x.id));
    this.lenses = { rev: lenses.rev, list: lenses.lenses };
    if (this.adapters === cachedAdapters) this.adapters = adapters;
    api.lastSeq = entries.length ? entries[entries.length - 1].seq : st.seq || 0;
    this.targets = targets || [];
    this.topology = topo || await api.topology(sid, { state: st, steps }).catch(() => this.topology);
    if (gen !== this._bootGen || sw !== this._switchGen || this.sid !== sid || this.api !== api) return;
    this.approvals = approvals || [];
    this.projects = projects || [];
    if (Array.isArray(quotas)) this.quotas = quotas;
    this.subtasks = { ...this.subtasks, tasks: subtasks || [], conflicts: subConflicts || [] };
    this.heartbeat = hb || null;
    this.browser = browser || null;
    // replay in-flight turns so a reload mid-turn shows the stream so far
    const inflight = inFlight(st);
    for (const t of st.turns || []) if (inflight.has(t.id)) await this.replayTurn(t);
    if (gen !== this._bootGen || sw !== this._switchGen || this.sid !== sid || this.api !== api) return;
    if (!this._apiBound) {
      this._apiBound = true;
      api.on((type, data) => { if (this.api === api) this.onEvent(type, data); });
    }
    api.connect();
    this.ready = true;
    this._catchUp = false;
    this.refreshSessions();
    this._pollAdapters(gen, sw, sid, api);
  }
  _pollAdapters(gen, sw, sid, api, retries = 5) {
    const current = () => gen === this._bootGen && sw === this._switchGen && this.sid === sid && this.api === api;
    const discovering = () => Object.values(this.adapters).some((ad) => ad.discovering === true);
    if (!retries || !current() || !discovering()) return;
    setTimeout(async () => {
      if (!current() || !discovering()) return;
      const cached = this.adapters;
      const adapters = await api.adapters();
      if (!current()) return;
      if (this.adapters === cached && Object.keys(adapters).length) {
        this.adapters = adapters;
        this.emit('state');
      }
      this._pollAdapters(gen, sw, sid, api, retries - 1);
    }, 1500);
  }
  async switchSession(newSid) {
    if (!newSid || newSid === this.sid) return false;
    this.api.close();
    this._switchGen = (this._switchGen || 0) + 1;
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
    this.standing = null;
    this.approvals = [];
    this.projects = [];
    this.heartbeat = null;
    this.browser = null;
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
    const sw = this._switchGen, sid = this.sid, api = this.api;
    const L = this.liveFor(t.id, t.seat, t);
    const evs = await api.turnLive(t.id, L.lastI).catch(() => []);
    if (sw !== this._switchGen || sid !== this.sid || api !== this.api) return L;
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
    const sw = this._switchGen, sid = this.sid, liveMap = this.live;
    setTimeout(() => {
      if (sw !== this._switchGen || sid !== this.sid || this.live !== liveMap) return;
      if (this.live.get(L.id) === L) this.live.delete(L.id);
      this.emit('live', L, null);
    }, 1500);
  }
  liveFor(tid, seat, meta) {
    let L = this.live.get(tid);
    if (!L) {
      L = { id: tid, seat, events: [], text: '', error: '', thinking: '', tools: [], status: 'running',
        currentAction: '', lastEventAt: Date.now(), stall: null, protocolError: '',
        authNeeded: null, rateLimit: null, plan: null, callUsage: null, cmdTail: [], tabNavigated: null,
        injections: new Map(), injected: [],
        trigger_from: meta?.trigger_from ?? null, trigger: meta?.trigger ?? null,
        reply_to: meta?.reply_to ?? null, started: meta?.started || new Date().toISOString(), lastI: 0 };
      this.live.set(tid, L);
    }
    if (meta) { L.trigger_from = meta.trigger_from ?? L.trigger_from; L.trigger = meta.trigger ?? L.trigger; L.reply_to = meta.reply_to ?? L.reply_to; }
    return L;
  }
  _setInject(L, seq, state, ver) {
    if (seq == null) return;
    const prev = L.injections.get(seq);
    if (prev && prev.version > ver) return;
    L.injections.set(seq, { state, version: ver });
    if (state === 'injected' && !(L.injected || []).includes(seq)) (L.injected ||= []).push(seq);
  }
  applyLive(L, ev) {
    if (ev.i && ev.i <= L.lastI) return false;
    if (ev.i) L.lastI = ev.i;
    L.events.push(ev);
    L.lastEventAt = ev.ts ? (Date.parse(ev.ts) || Date.now()) : Date.now();
    const d = ev.data || {};
    const ver = ev.i || L.events.length;
    switch (ev.ev) {
      // a streamed delta continues the same paragraph; a whole line gets one break; a whole block gets a blank line
      case 'thinking':
        L.rateLimit = null;
        L.currentAction = L.currentAction || '思考中';
        if (d.delta) L.thinking += ev.text || '';
        else L.thinking += (L.thinking && !L.thinking.endsWith('\n') ? '\n' : '') + (ev.text || '');
        break;
      case 'text':
        L.rateLimit = null;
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
        L.rateLimit = null;
        L.currentAction = d.name || d.tool || ev.text || '工具';
        L.tools.push({ id: d.id ?? L.tools.length, name: d.name || d.tool || '', text: ev.text || '', done: false });
        break;
      case 'tool_end': {
        const t = L.tools.find((x) => x.id === d.id && !x.done) || L.tools.find((x) => !x.done);
        if (t) t.done = true;
        break;
      }
      case 'subagent': {
        L.stall = null;
        L.rateLimit = null;
        const tid = d.task_id ?? d.id ?? L.tools.length;
        const done = ['done', 'completed', 'failed'].includes(d.status);
        const existing = L.tools.find((x) => x.subagent && x.id === tid);
        const label = d.summary || d.name || ev.text || '子任务';
        if (existing) { existing.done = done; if (label) existing.name = label; if (ev.text || d.summary) existing.text = ev.text || d.summary; }
        else L.tools.push({ id: tid, name: label, text: ev.text || d.summary || '', done, subagent: true });
        break;
      }
      case 'plan_update': {
        const steps = Array.isArray(d.plan) ? d.plan : Array.isArray(d.steps) ? d.steps : null;
        const done = d.done ?? d.completed ?? (steps ? steps.filter((s) => s && (s.status === 'completed' || s.status === 'done')).length : null);
        const total = d.total ?? (steps ? steps.length : null);
        const active = steps ? steps.find((s) => s && (s.status === 'in_progress' || s.status === 'running')) : null;
        L.plan = { done, total, current: d.current || active?.step || active?.title || ev.text || '', steps };
        break;
      }
      case 'usage':
        L.rateLimit = null;
        L.callUsage = { ...d };
        break;
      case 'cmd_tail': {
        const line = String(ev.text || d.output || '').trim().slice(-240);
        if (line) L.cmdTail = [...(L.cmdTail || []), line].slice(-12);
        break;
      }
      case 'auth_or_captcha_needed':
        L.authNeeded = { ...d, text: ev.text || d.reason || '待人工验证', ts: ev.ts };
        break;
      case 'rate_limit_backoff':
        L.rateLimit = { ...d, text: ev.text || d.reason || '限流退避', retry_after_sec: d.retry_after_sec ?? d.delay_sec ?? null, ts: ev.ts };
        break;
      case 'tab_navigated':
        L.tabNavigated = { url: d.url || ev.text || '', needs_reconciliation: d.needs_reconciliation !== false, ts: ev.ts };
        break;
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
      case 'workspace_ready':
        L.status = 'starting';
        L.waiting_on = null;
        L.currentAction = '启动中';
        break;
      case 'look_only': // it stopped waiting for the workspace and runs read-only, because the person is waiting on it
        L.status = 'starting';
        L.waiting_on = null;
        L.lookOnly = { ...d };
        L.currentAction = '先只读回答';
        break;
      case 'stall_warning':
        L.stall = { ...d, text: ev.text || d.reason || '长时间无新事件', ts: ev.ts };
        break;
      case 'protocol_error':
        L.protocolError = ev.text || d.reason || '协议解析错误';
        break;
      case 'inject':
        this._setInject(L, d.seq, d.state === 'consumed' ? 'injected' : d.state === 'written' ? 'written' : d.state, ver);
        break;
      case 'inject_written':
        this._setInject(L, d.seq, 'written', ver);
        break;
      case 'inject_acked':
        this._setInject(L, d.seq, 'injected', ver);
        break;
      case 'inject_requeued':
        this._setInject(L, d.seq, 'requeued', ver);
        break;
      case 'start':
        L.status = 'running';
        L.stall = null;
        L.authNeeded = null;
        L.rateLimit = null;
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

  deliveryState(seq) {
    if (seq == null) return null;
    const seqOf = (q) => (q && typeof q === 'object' ? q.seq : q);
    const inQueue = (this.seats || []).some((s) => (s.queue || []).some((q) => seqOf(q) === seq));
    let best = null;
    for (const L of this.live?.values?.() || []) {
      if (!IN_FLIGHT.has(L.status) && !inQueue) continue;
      const rec = L.injections?.get(seq);
      if (rec && (!best || rec.version >= best.version)) best = rec;
    }
    if (best) {
      if (best.state === 'requeued') return inQueue ? 'requeued' : null;
      return best.state;
    }
    for (const t of this.state?.turns || []) {
      if (!IN_FLIGHT.has(t.status)) continue;
      for (const item of t.injected || []) {
        if (typeof item === 'number' && item === seq) return 'injected';
        if (item && typeof item === 'object' && item.seq === seq) {
          if (item.consumed || item.state === 'consumed') return 'injected';
          if (item.written || item.state === 'written') return 'written';
        }
      }
    }
    return inQueue ? 'queued' : null;
  }

  /** Whom a turn waiting for the workspace is waiting for (its waiting_on record), as a phrase for the person. */
  /** What a turn in flight is doing right now, in the person's words (kit words.live): the call it is inside,
   *  with the file that call names when it names one. Nothing between calls: the typing dots already say so. */
  doing(L) {
    const call = L.tools[L.tools.length - 1];
    if (!call || call.done) return '';
    const words = this.state?.words?.live || {};
    const row = (words.tools || []).find((r) => new RegExp(r.match, 'i').test(call.name || ''));
    if (!row) return String(words.other || '{name}').replace('{name}', call.name || '');
    const target = (String(call.text || '').match(/[^\s\\/"'()]+\.[A-Za-z0-9]{1,8}(?=[\s"')]|$)/g) || []).pop();
    return target || !row.bare ? row.say.replace('{target}', target || '') : row.bare;
  }

  waitingPhrase(waitingOn) {
    const seat = waitingOn?.seat_id;
    return seat ? `在等「${this.label(seat)}」用完工作区` : '在等工作区空出来';
  }

  seatSlotStatus(seatId) {
    const candidates = [];
    const t = this.topoSeat(seatId);
    const lives = [...(this.live?.values?.() || [])].filter((L) => L.seat === seatId && IN_FLIGHT.has(L.status));
    const bindings = (this.browser?.bindings || []).filter((b) => b.seat_id === seatId && (!b.session_id || b.session_id === this.sid));
    for (const b of bindings) {
      if (b.submission_state === 'auth_or_captcha_needed') {
        candidates.push({ rank: 10, kind: 'auth_or_captcha_needed', tone: 'bad', text: '待验证', detail: '浏览器会话需要人工验证 / 登录' });
      } else if (b.needs_reconciliation || b.submission_state === 'needs_reconciliation') {
        candidates.push({ rank: 10, kind: 'needs_reconciliation', tone: 'bad', text: '待核对', detail: '浏览器发生页面跳转，待核对结果' });
      }
    }
    for (const L of lives) {
      if (L.authNeeded) candidates.push({ rank: 10, kind: 'auth_or_captcha_needed', tone: 'bad', text: '待验证', detail: L.authNeeded.text || '需要人工验证' });
      if (L.tabNavigated?.needs_reconciliation) candidates.push({ rank: 10, kind: 'needs_reconciliation', tone: 'bad', text: '待核对', detail: L.tabNavigated.url || '标签页已跳转' });
      if (L.protocolError) candidates.push({ rank: 20, kind: 'protocol_error', tone: 'bad', text: '协议错误', detail: L.protocolError });
      if (L.status === 'waiting_workspace') candidates.push({ rank: 30, kind: 'waiting_workspace', tone: 'warn', text: '等待工作区锁', detail: this.waitingPhrase(L.waiting_on) });
      if (L.stall) candidates.push({ rank: 40, kind: 'stall_warning', tone: 'warn', text: L.stall.reason === 'repeated_tool_error' ? '工具反复失败' : '长时间静默', detail: L.stall.text });
      if (L.rateLimit) candidates.push({ rank: 50, kind: 'rate_limit_backoff', tone: 'warn', text: L.rateLimit.retry_after_sec != null ? `限流退避 ${Math.round(L.rateLimit.retry_after_sec)}s` : '限流退避', detail: L.rateLimit.text });
    }
    if (t?.status === 'waiting_workspace' || t?.waiting_on) {
      candidates.push({ rank: 30, kind: 'waiting_workspace', tone: 'warn', text: '等待工作区锁', detail: this.waitingPhrase(t.waiting_on) });
    }
    if (!candidates.length) return null;
    candidates.sort((a, b) => a.rank - b.rank);
    return candidates[0];
  }

  blockedItems() {
    const items = [];
    for (const s of this.seats || []) {
      const slot = this.seatSlotStatus(s.id);
      if (slot && slot.rank <= 40) items.push({ kind: 'seat', seat: s.id, label: this.label(s.id), text: slot.text, detail: slot.detail, tone: slot.tone });
    }
    for (const p of this.projects || []) {
      if (p.status === 'active' && (p.paused || p.blocked_reason)) {
        items.push({ kind: 'project', project: p.id, label: p.id, text: p.paused ? '已暂停' : p.blocked_reason, detail: p.goal || p.blocked_reason || '', tone: 'warn' });
      }
    }
    for (const b of this.browser?.bindings || []) {
      if (b.session_id && b.session_id !== this.sid) continue;
      if (b.takeover_active) items.push({ kind: 'browser', seat: b.seat_id, label: this.label(b.seat_id), text: '人工接管中', detail: b.page_url || '', tone: 'warn' });
    }
    return items;
  }
  blockedCount() { return this.blockedItems().length; }

  /* ------------------------------------------------------------ SSE */
  onEvent(type, data) {
    switch (type) {
      case 'entry':
        if (data && !this.entries.some((e) => e.seq === data.seq)) { this.entries.push(data); this.emit('entry', data); }
        if (data?.data?.turn && !data.data.live && this.live.has(data.data.turn)) {
          const L = this.live.get(data.data.turn);
          this.live.delete(data.data.turn);
          this.emit('live', L, data);
        }
        this._refreshState();
        break;
      case 'turn': {
        if (!data || !data.turn) break;
        const L = this.liveFor(data.turn, data.seat);
        if (this.applyLive(L, data)) this.emit('live', L, data);
        if (['start', 'end', 'wait', 'waiting_workspace', 'stall_warning', 'protocol_error',
          'auth_or_captcha_needed', 'rate_limit_backoff', 'tab_navigated', 'inject_requeued', 'inject_acked'].includes(data.ev)) this._refreshState();
        if (data.ev === 'end') this.endLive(L);
        break;
      }
      case 'step':
        if (data && !this.steps.some((s) => s.n === data.n)) { this.steps.push(data); this.steps.sort((a, b) => a.n - b.n); }
        this.emit('steps', data);
        this._refreshTargets();
        this._refreshState();
        break;
      case 'seats': case 'session': case 'topology': case 'project': this._refreshState(); break;
      case 'approval': this.refreshApprovals(); break;
      case 'subtask': this.refreshSubtasks(); break;
      case 'browser': this.refreshBrowser(); break;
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
    const sw = this._switchGen, sid = this.sid, api = this.api;
    try {
      const since = this.entries.length ? this.entries[this.entries.length - 1].seq : 0;
      const [more, steps] = await Promise.all([api.logAll(since), api.steps()]);
      if (sw !== this._switchGen || sid !== this.sid || api !== this.api) return;
      const have = new Set(this.entries.map((e) => e.seq));
      for (const e of more) if (!have.has(e.seq)) this.entries.push(e);
      this.entries.sort((a, b) => a.seq - b.seq);
      this.steps = steps;
      if (this.entries.length) api.lastSeq = Math.max(api.lastSeq, this.entries[this.entries.length - 1].seq);
    } catch (e) { console.warn('[store] catch-up', e); } // keep what is shown; the next reconnect tries again
    if (sw !== this._switchGen || sid !== this.sid || api !== this.api) return;
    this.emit('entries');
    this.emit('steps', null);
    await this.refreshState();
    await this.refreshTargets();
  }
  /** Take the kernel's one-answer view. `since` is the board seq at which this window started watching: asked with
   *  it, the answer keeps work orders that were closed after that in view. */
  keepStanding(answer) {
    if (answer) this.standing = { ...answer, since: this.standing?.since ?? answer.seq };
  }
  async refreshState() {
    const gen = (this._stateGen = (this._stateGen || 0) + 1);
    const sw = this._switchGen, sid = this.sid, api = this.api;
    try {
      const catchUp = !!this._catchUp;
      this._catchUp = false;
      const canTopo = api.caps.topology !== false;
      const [st, topoPre, approvals, projects, standing] = await Promise.all([
        api.state(),
        canTopo ? api.topology(sid).catch(() => null) : Promise.resolve(null),
        api.approvals('pending').catch(() => null),
        api.projects().catch(() => null),
        api.standing(this.standing?.since).catch(() => null),
      ]);
      if (gen !== this._stateGen || sw !== this._switchGen || this.sid !== sid || this.api !== api) return;
      this.state = st;
      this.keepStanding(standing);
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
        if (gen !== this._stateGen || sw !== this._switchGen || this.sid !== sid || this.api !== api) return;
      }
      // a live record whose turn the kernel already holds as finished (its `end` passed while we were not listening)
      // is settled from the turn itself, so no bubble stays "running" for ever
      for (const L of [...this.live.values()]) {
        if (!IN_FLIGHT.has(L.status)) { this.endLive(L); continue; }
        let t = byId.get(L.id);
        if (!t && catchUp) t = await api.turn(L.id).catch(() => null);
        if (gen !== this._stateGen || sw !== this._switchGen || this.sid !== sid || this.api !== api) return;
        if (t?.status && (st.inflight_turns ? !inflight.has(t.id) : !IN_FLIGHT.has(t.status))) {
          this.endLive(L, t.status);
          this.emit('live', L, null);
        }
      }
      const topo = topoPre || await api.topology(sid, { state: st, steps: this.steps });
      if (gen !== this._stateGen || sw !== this._switchGen || this.sid !== sid || this.api !== api) return;
      this.topology = topo;
      this.emit('state');
    } catch (e) { console.warn('[store] state', e); }
  }
  async refreshApprovals() {
    const sw = this._switchGen, sid = this.sid, api = this.api;
    const rows = await api.approvals('pending').catch(() => null);
    if (sw !== this._switchGen || sid !== this.sid || api !== this.api || !Array.isArray(rows)) return;
    this.approvals = rows;
    this.emit('approvals');
    this.emit('v2');
  }
  async refreshSubtasks() {
    const sw = this._switchGen, sid = this.sid, api = this.api;
    const [tasks, events, conflicts] = await Promise.all([
      api.subtasks().catch(() => null),
      api.subtaskEvents(this.subtasks.lastSeq || 0).catch(() => []),
      api.subtaskConflicts().catch(() => null),
    ]);
    if (sw !== this._switchGen || sid !== this.sid || api !== this.api) return;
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
    const sw = this._switchGen, sid = this.sid, api = this.api;
    const rows = refresh ? await api.quotas(true) : await api.quotas(false).catch(() => null);
    if (sw !== this._switchGen || sid !== this.sid || api !== this.api) return this.quotas;
    if (Array.isArray(rows)) { this.quotas = rows; this.emit('quotas'); this.emit('v2'); }
    return this.quotas;
  }
  async refreshBrowser() {
    const sw = this._switchGen, sid = this.sid, api = this.api;
    const b = await api.browserStatus().catch(() => null);
    if (sw !== this._switchGen || sid !== this.sid || api !== this.api) return this.browser;
    if (b) { this.browser = b; this.emit('browser'); this.emit('v2'); }
    return this.browser;
  }
  async refreshAdapters(refresh = false) {
    const api = this.api;
    const ads = await api.adapters(refresh).catch(() => null);
    if (this.api !== api || !ads || !Object.keys(ads).length) return this.adapters;
    this.adapters = ads;
    this.emit('adapters');
    this.emit('state');
    return this.adapters;
  }
  async refreshTargets() {
    const sw = this._switchGen, sid = this.sid, api = this.api;
    const targets = await api.targets().catch(() => null);
    if (sw !== this._switchGen || sid !== this.sid || api !== this.api || !targets) return;
    this.targets = targets;
    this.emit('targets');
  }
  async refreshLenses() {
    const sw = this._switchGen, sid = this.sid, api = this.api;
    const r = await api.lenses().catch(() => null);
    if (sw !== this._switchGen || sid !== this.sid || api !== this.api || !r) return;
    this.lenses = { rev: r.rev, list: r.lenses };
    this.emit('lenses');
  }
  async refreshSessions() {
    const sw = this._switchGen, api = this.api;
    const rows = await api.sessions().catch(() => null);
    if (sw !== this._switchGen || api !== this.api || !rows) return;
    this.sessions = rows;
    this.emit('sessions');
  }
}
