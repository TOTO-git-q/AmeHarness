// 沟通: the human <-> seat conversation. The column head is the card of the seat you are talking to right now — the
// tree root by default, or any seat you picked (the "发给" chip, a topology card's 对话 key); it carries that seat's
// model (one click to switch vendor / model / effort), its gauges, and a stop key while it works.
// Bubbles are JINE style (me right/green, seats left/ice); a seat's reply is read as Markdown (code blocks with a copy
// key); a failed / timed-out / stopped turn says so in red under its bubble. Open asks to `you` keep an answer field.
// The same column has a second reading of the same log, one click away: 黑板 = the whole board as it really is, every
// entry in seq order (who -> whom, delegations and reports between seats, decisions with their state and keys, pins,
// asks). 沟通 is the filtered view (what concerns `you`); 黑板 is the log itself minus the bookkeeping `mark` entries.
import { h, fill, HUMAN, seatColor, fmtTime, fmtNum, icon, rafThrottle, basename, IN_FLIGHT } from './util.js';
import { avatar, meters, typing, envelopes, seatTip, kv, asksForYou, toolCells, planCells } from './seatviz.js';
import { modelDisplay, modelName, effortPlan, effortOfModel, seatSwitch, openModelPickerPopover, labelFollowsModel } from './modelpicker.js';
import { initNowBar } from './nowbar.js';
import { receiptOf, receiptCard } from './receipt.js';
import { renderMarkdown, folded } from './md.js';
import { stateWord, opsFor, opKey } from './words.js';
import { tip } from './tip.js';
import { toast } from './toast.js';
import { seatNickname, toggleWindow } from './windows.js';

const STATEFUL = new Set(['mark', 'worklog', 'pin', 'ask']); // §2's four kernel kinds; every other kind is a message
const STATUS_WORD = {
  failed: '执行失败', timeout: '已超时', stopped: '已手动停止', no_reply: '这一轮没有输出',
  blocked: '受阻', in_progress: '尚未完成', invalid_receipt: '回执无效', no_receipt: '没有回执',
};

function replyStatus(entry) {
  const data = entry.data || {};
  if (data.status && data.status !== 'done') return data.status;
  return data.delivery_status || (data.signals?.includes('no_reply') ? 'no_reply' : data.receipt?.status);
}

export function initChat(root, store, ui) {
  const head = h('div.root-node#root-node');
  const boardN = h('small.cm-n');
  const chatTab = h('button', { 'aria-checked': 'true', dataset: { mode: 'chat' } }, '沟通');
  const boardTab = h('button', { 'aria-checked': 'false', dataset: { mode: 'board' } }, h('span', '黑板'), boardN, h('i.cm-dot', { hidden: true }));
  const modeBar = h('div.chat-modebar', h('div.ngo-seg.chat-mode', { role: 'radiogroup' }, chatTab, boardTab));
  tip(chatTab, () => h('div.tip-text', '只看和你有关的对话'));
  tip(boardTab, () => kv([['条目', boardItems().length], ['未决决策', (store.state?.worklog || []).filter((w) => w.state === 'open').length], ['待答提问', (store.state?.asks || []).filter((a) => a.state === 'open').length]], '黑板本体：整块日志，按 #seq 顺序'));
  const scroll = h('div.chat-scroll');
  // a reply's link to a local file opens it on the stage; a relative path is read against the session's folder
  scroll.addEventListener('click', (ev) => {
    const a = ev.target.closest?.('a.md-file');
    if (!a) return;
    ev.preventDefault();
    let path = a.dataset.path || '';
    const base = store.session.cwd || '';
    if (base && !/^([A-Za-z]:[\\/]|[\\/])/.test(path)) path = base.replace(/[\\/]+$/, '') + '/' + path.replace(/^\.[\\/]/, '');
    ui.openRef({ path });
  });
  const flow = h('div.chat-flow');
  const liveBox = h('div.chat-live');
  const toBottom = h('button.to-bottom', { hidden: true, onclick: () => stick(true) }, h('img', { src: '/ui/ngo/img/JINE_button_tobottom.png', width: 30, height: 30, alt: '' }));
  tip(toBottom, () => h('div.tip-text', '回到最新消息'));
  scroll.append(flow, liveBox);
  // open questions to you: one small key by the model pill; the questions themselves stay in the conversation
  const askChip = h('button.comp-pill.ask-chip', { type: 'button', hidden: true });
  const dirBar = h('div.comp-dir', { hidden: true });
  const quotes = h('div.quote-chips', { hidden: true });
  const fileIn = h('input', { type: 'file', multiple: true, hidden: true });
  const addBtn = h('button.comp-icon-btn.comp-add', { type: 'button' }, h('span.plus'));
  tip(addBtn, () => h('div.tip-text', '添加文件'));
  const modelBtn = h('button.comp-pill.comp-model-btn', { type: 'button' });
  const effortBtn = h('button.comp-pill.comp-effort-btn', { type: 'button', hidden: true });
  const input = h('textarea.comp-input', { rows: 1, spellcheck: false, placeholder: '发消息…' });
  const stopBtn = h('button.comp-stop-btn', { type: 'button', hidden: true }, h('i.sq'), h('span', '停止'));
  const sendBtn = h('button.send-btn', { type: 'button' }, icon('send', 16));
  const compBox = h('div.comp-box', dirBar, quotes, input,
    h('div.comp-bar', addBtn, modelBtn, effortBtn, askChip, h('span.grow'), stopBtn, sendBtn, fileIn));
  const comp = h('div.composer', compBox);
  const nowBar = h('div.now-bar', { hidden: true });
  root.append(head, modeBar, nowBar, h('div.chat-mid', scroll, toBottom), comp);
  initNowBar(nowBar, store, ui);

  const lastSeq = () => (store.entries.length ? store.entries[store.entries.length - 1].seq : 0);
  const S = { to: null, refs: [], atBottom: true, mode: 'chat', boardSeen: lastSeq(), boardLimit: 300, open: new Set(), sending: false, optSend: null, states: null, liveRows: new Map(), askDrafts: new Map(),
    idx: null, bubbles: new Map(), rows: new Map() };
  // Unsent words survive the page re-fetching itself (a stale handshake token, see api.js) or zero-reload session switch.
  const DRAFT_KEY = 'hb-unsent:' + (store.session.id || new URLSearchParams(location.search).get('session') || '');
  try {
    const kept = JSON.parse(sessionStorage.getItem(DRAFT_KEY) || 'null');
    sessionStorage.removeItem(DRAFT_KEY);
    if (kept) {
      if (kept.text) { input.value = kept.text; store.setDraft(store.root, kept.text); }
      for (const [seq, text] of kept.asks || []) S.askDrafts.set(seq, text);
    } else {
      const saved = store.getDraft(store.root);
      if (saved) input.value = saved;
    }
  } catch { /* storage unavailable: nothing to restore */ }
  window.addEventListener('hb:stale-token', () => {
    try { sessionStorage.setItem(DRAFT_KEY, JSON.stringify({ text: input.value, asks: [...S.askDrafts] })); } catch { /* best effort */ }
    location.reload();
  }, { once: true });
  ui.chat = { addRef, attachFiles, setRecipient, focus: () => input.focus(), get recipient() { return recipient(); }, get activeId() { return recipient(); }, input, refs: () => S.refs, setMode, get mode() { return S.mode; },
    reveal: (seq) => flashRow(seq), paintHead: () => paintHead() };
  chatTab.onclick = () => setMode('chat');
  boardTab.onclick = () => setMode('board');
  function setMode(m) {
    S.mode = m === 'board' ? 'board' : 'chat';
    chatTab.setAttribute('aria-checked', String(S.mode === 'chat'));
    boardTab.setAttribute('aria-checked', String(S.mode === 'board'));
    root.dataset.mode = S.mode;
    if (S.mode === 'board') S.boardSeen = lastSeq();
    flow.dataset.sig = ''; // never a valid signature of either view: the switch always repaints
    paintFlow(); paintLive(); paintMode();
    stick(true);
  }

  /** The seat this column talks to: the one picked, while it exists; else the tree root. */
  function recipient() { return S.to && store.seat(S.to) ? S.to : store.root; }
  function setRecipient(id) {
    const prev = recipient();
    if (prev) store.setDraft(prev, input.value);
    S.to = id && id !== store.root ? id : null;
    const next = recipient();
    input.value = next ? store.getDraft(next) : '';
    autosize();
    paintComposer(); paintHead(); paintFlow(); paintLive();
    ui.topo?.markActive?.();
    ui.wires?.();
    input.focus();
  }

  /* ---------------------------------------------------------------- the head: the seat you are talking to */
  function paintHead() {
    const id = recipient();
    const s = id ? store.seat(id) : null;
    head.classList.toggle('directed', !!s && id !== store.root);
    if (s && !store.archived && head.dataset.seat === id && head.querySelector('.nick-in')) return;
    if (!s) { fill(head, h('div.av.ghost'), h('div.rn-main', h('div.skel-line'))); head.dataset.seat = ''; head.dataset.sig = ''; return; }
    const t = store.topoSeat(id) || {};
    const running = t.status === 'running';
    const busy = IN_FLIGHT.has(t.status) || [...store.live.values()].some((L) => L.seat === id && IN_FLIGHT.has(L.status));
    const isRoot = id === store.root;
    // rebuilt only when something structural changed (exclude idle_sec so head never rebuilds every second!)
    const sig = JSON.stringify([id, isRoot, s.label, s.harness, s.model, s.effort, t.status, (t.queue || []).length, busy, asksForYou(store, id).length, store.archived,
      s.metrics?.ctx_tokens, s.cache, s.lease?.handle, Object.keys(store.adapters || {}).length]);
    if (head.dataset.sig === sig) return;
    head.dataset.sig = sig;
    const av = avatar(id, s.label, { size: 28, running });
    seatTip(av, store, id);
    const role = h(`span.rn-role${isRoot ? '.root' : ''}`, isRoot ? '主控' : '定向');
    const back = isRoot ? null : h('button.rn-back', { type: 'button', onclick: (e) => { e.stopPropagation(); setRecipient(null); } }, '↩ 回到主控');
    const name = h('span.rn-name', s.label || s.id);
    fill(head,
      h('div.rn-av', av, asksForYou(store, id).length ? h('span.bang', '!') : null),
      h('div.rn-main',
        h('div.rn-row', seatNickname(name, store, s, paintHead), role, back, h('span.rn-meters', meters(s, store.adapters), running ? typing() : null, envelopes((t.queue || []).length)))));
    head.dataset.seat = id;
    head.style.setProperty('--seat', seatColor(id));
  }
  head.onclick = (e) => {
    if (e.target.closest('.meters, button, input')) return;
    toggleSeat(recipient(), head);
  };
  function toggleSeat(id, anchor) {
    if (store.seat(id) && !toggleWindow('seat:' + id, () => ui.openSeat(id, anchor)) && ui.topo?.selected) ui.topo.select(null);
  }
  /** Change a seat's vendor / model / tier (every control that does so goes through here). false: it was refused. */
  async function applySwitch(id, v) {
    const s = store.seat(id);
    if (!s) return false;
    const sw = seatSwitch(store.adapters, s, v);
    try { await store.api.patchSeat(id, sw.patch); }
    catch (e) {
      toast(e.status === 409 ? `「${s.label || id}」正在运行：先停止它的回合，再更换厂商` : `切换失败：${e.message}`, 'bad', 6000);
      return false;
    }
    toast(sw.vendorChanged ? `已切换厂商，下回合将开启新租约：${sw.label}` : `已切换为 ${sw.label}`, 'ok', 3600);
    await store.refreshState();
    return true;
  }
  function openPicker(id, anchor) {
    const s = store.seat(id);
    if (!s || store.archived) return;
    openModelPickerPopover(anchor, {
      adapters: store.adapters, quotas: store.quotas, harness: s.harness, model: s.model || '', effort: s.effort || '', title: `切换「${s.label || id}」的模型`, seat: s,
      onConfigureApi: (pid, el) => ui.openProviders?.(pid, el || anchor),
      onRefreshModels: async () => await store.refreshAdapters?.(true),
      onApply: (v) => applySwitch(id, v),
    });
  }

  /* ---------------------------------------------------------------- message flow */
  const isProposal = (e) => !!(e.data && e.data.propose);
  const stateOf = (e) => (S.states || boardStates()).get(e.seq) ?? e.state ?? null;
  const visible = (e) => {
    if (isProposal(e)) return false;
    // what answers the board's own notes is for the person too (the kernel now addresses those replies to the person)
    const voice = store.state?.board_voice;
    if (!STATEFUL.has(e.kind)) return e.from === HUMAN || (e.to || []).includes(HUMAN) || (e.to || []).includes('*') || (!!voice && (e.to || []).includes(voice));
    // an ask to you stays where it was asked; while open it carries its own answer field (see bubble)
    if (e.kind === 'ask' && (e.to || []).includes(HUMAN)) {
      const st = stateOf(e);
      return !!st && (st !== 'open' || (S.idx ? S.idx.asks : newestOpenAsks()).get(askKey(e))?.seq === e.seq); // an older open copy stays out
    }
    return false;
  };
  // a proposal is a one-click button under the reply of the turn that proposed it (its `re` may point at the trigger)
  function proposalHost(p) {
    const tid = p.data?.turn;
    if (tid) { const r = store.entries.find((x) => x.kind !== 'mark' && !isProposal(x) && x.data?.turn === tid && x.from === p.from && visible(x)); if (r) return r.seq; }
    const re = store.entries.find((x) => x.seq === p.re);
    if (re && re.from === p.from) return re.seq;
    return store.entries.find((x) => x.re === p.re && x.from === p.from && !isProposal(x) && visible(x))?.seq ?? p.re;
  }
  const openProposal = (p) => (p.propose_state || p.state) === 'open' && (p.to || []).includes(HUMAN);
  const proposalsFor = (seq) => S.idx ? S.idx.props.get(seq) || [] : (store.state?.proposals || []).filter((p) => openProposal(p) && proposalHost(p) === seq);
  const isMarker = (e) => STATEFUL.has(e.kind) && e.kind !== 'mark';
  /** How many pins / decisions / asks a reply carried. Asked once per entry per paint: from the paint's index when
   *  there is one (2026-11-30: scanning every entry for every entry froze a 1000-entry session for most of a second). */
  const markerCount = (reply) => S.idx ? (S.idx.byRe.get(reply.seq) || 0) + (reply.data?.turn ? S.idx.byTurn.get(reply.data.turn) || 0 : 0)
    : store.entries.filter((e) => isMarker(e) && (e.re === reply.seq || (reply.data?.turn && e.data?.live && e.data.turn === reply.data.turn))).length;
  /** One pass over the session for everything the per-entry tests need; lives for one paint (like S.states). */
  function buildIdx() {
    const byRe = new Map(), byTurn = new Map(), props = new Map();
    for (const e of store.entries) {
      if (!isMarker(e)) continue;
      if (e.re != null) byRe.set(e.re, (byRe.get(e.re) || 0) + 1);
      if (e.data?.live && e.data.turn) byTurn.set(e.data.turn, (byTurn.get(e.data.turn) || 0) + 1);
    }
    for (const p of store.state?.proposals || []) {
      if (!openProposal(p)) continue;
      const host = proposalHost(p);
      if (!props.has(host)) props.set(host, []);
      props.get(host).push(p);
    }
    return { byRe, byTurn, props, asks: newestOpenAsks() };
  }
  function withIdx(fn) {
    if (S.idx) return fn();
    S.idx = buildIdx();
    try { return fn(); } finally { S.idx = null; }
  }
  const failedOf = (e) => !!e.data?.error || Object.hasOwn(STATUS_WORD, replyStatus(e));
  const looksMd = (s) => /```|^\s{0,3}(#{1,3}\s|[-*+]\s|\d+[.)]\s|>|\|)|\*\*|`[^`]+`/m.test(s);
  // an entry's text never changes once written: strip its marker lines once (per set of marker names), not per paint
  const shownCache = new WeakMap();
  const shown = (e) => {
    if (!(e.data?.turn || store.seat(e.from))) return String(e.text ?? '');
    const names = store.markerNames.join(',');
    const c = shownCache.get(e);
    if (c && c.names === names) return c.text;
    const text = store.shown(e.text, e.from);
    shownCache.set(e, { names, text });
    return text;
  };
  const replyToYou = (e) => e.kind === 'msg' && e.from !== HUMAN && e.data?.turn && !e.data.live && (e.to || []).includes(HUMAN);
  const emptyReply = (e, text = shown(e)) => replyToYou(e) && !text.trim() && !(e.refs || []).some(Boolean) &&
    !failedOf(e) && !markerCount(e) && !proposalsFor(e.seq).length;

  /** A turn that did not finish says so in one line; what the machine said about it (exit code, error text, the way
   *  to its stderr) opens under that line. What the person can do about it stays in sight. */
  const sameFailure = (a, b) => a.from === b.from && failedOf(a) && failedOf(b) && !shown(a).trim() && !shown(b).trim() &&
    replyStatus(a) === replyStatus(b) && (a.data?.error || '') === (b.data?.error || '');
  function errBar(e, times = 1) {
    const d = e.data || {};
    const status = replyStatus(e);
    const label = (STATUS_WORD[status] || '执行出错') + (times > 1 ? ` ×${times}` : '');
    const detail = d.error || d.receipt?.blocker;
    const more = d.turn ? h('button.be-more', { type: 'button', onclick: (ev) => { ev.stopPropagation(); ui.inspectTurn?.(d.turn, 'stderr'); } }, '查看 stderr / 详情 ›') : null;
    // What a failed turn offers follows from what ran it (the adapter that turn used), never from the error's wording:
    // a seat that drives a browser gets the browser, a seat that talks to an API with a key gets the key settings.
    const harness = store.turnById(d.turn)?.harness || store.seat(e.from)?.harness || null;
    const ad = store.adapters?.[harness] || {};
    const browser = ad.capabilities?.browser && typeof ui.openBrowser === 'function'
      ? h('button.be-more', { type: 'button', onclick: (ev) => { ev.stopPropagation(); ui.openBrowser({ seatId: e.from }); } }, '打开右侧浏览器 ›')
      : null;
    const apiCfg = ad.api_auth && typeof ui.openProviders === 'function'
      ? h('button.be-more', { type: 'button', onclick: (ev) => { ev.stopPropagation(); ui.openProviders(harness, ev.currentTarget); } }, '配置 API 密钥 ›')
      : null;
    return h(`div.b-err${status === 'stopped' ? '.stopped' : ''}`,
      h('details.be-d', h('summary.be-head', status === 'stopped' ? null : icon('warning', 16), h('b.be-label', label)),
        d.exit_code != null ? h('span.be-code', `退出码 ${d.exit_code}`) : null,
        detail ? h('div.be-text', String(detail).slice(0, 1200)) : null, more),
      browser, apiCfg);
  }

  function bubble(e, times = 1) {
    const me = e.from === HUMAN;
    const text = shown(e);
    if (emptyReply(e, text)) {
      return h('button.bb-link.b-empty', { type: 'button', dataset: { seq: e.seq },
        onclick: () => ui.inspectTurn(e.data.turn, 'prompt') }, '这一轮没有输出');
    }
    const refs = (e.refs || []).filter(Boolean);
    const kids = [];
    if (!me && e.kind === 'ask') kids.push(h('span.q-mark', '?'));
    if (me) kids.push(text);
    else if (receiptOf(e)) kids.push(receiptCard(e, ui, { open: true }));
    else if (text) kids.push(folded(renderMarkdown(text), store.state?.words?.reading));
    let b = null;
    if (text || refs.length || (!me && e.kind === 'ask')) {
      b = h(`div.bubble${me ? '.me' : ''}`, kids);
      if (refs.length) b.append(h('div.b-refs', refs.map((r) => (me ? refChip(r, false) : refShot(r)))));
      tip(b, () => kv([['seq', e.seq], ['from', e.from], ['to', (e.to || []).join(', ')], ['kind', e.kind], ['ts', fmtTime(e.ts)], e.re != null ? ['re', '#' + e.re] : null, e.data?.turn ? ['turn', e.data.turn] : null]), { delay: 900 });
    }
    // decisions / pins a reply carried are shown where they belong (topology, pins), not as dots here
    const extra = [];
    const dv = me ? deliveryOf(e) : null;
    if (dv) extra.push(h(`div.b-deliv.${dv}`, stateWord(store, 'msg', dv)));
    if (!me && failedOf(e)) extra.push(errBar(e, times));
    if (isOpenAsk(e)) extra.push(answerField(e));
    const props = proposalsFor(e.seq);
    if (props.length) extra.push(h('div.props', props.map((p) => {
      const pr = p.data.propose;
      const actObj = pr.action && typeof pr.action === 'object' ? pr.action : null;
      const btn = h('button.ngo-btn.prop-btn', { disabled: store.archived || !actObj }, icon('play', 16), h('span', pr.label || '执行'));
      tip(btn, () => actObj ? kv([['method', actObj.method || 'POST'], ['path', actObj.path || '—'], ['body', JSON.stringify(actObj.body || {}).slice(0, 160)]], '执行') : h('div.tip-text', '不可执行'));
      let acting = false;
      btn.onclick = async () => {
        if (acting || !actObj || store.archived) return;
        acting = true;
        btn.disabled = true;
        try { await store.api.action(actObj); await store.api.mark({ re: p.seq, op: 'done' }); }
        catch (err) { toast(err.message, 'bad'); btn.disabled = false; }
        finally { acting = false; }
      };
      return btn;
    })));
    const who = me ? '' : whoOf(e.from, e.data?.turn);
    const row = h(`div.jrow${me ? '.me' : ''}`, { dataset: { seq: e.seq } },
      me ? null : avatarFor(e.from, who),
      h('div.jcol', me && (e.to || []).length && !(e.to || []).includes(store.root) ? h('div.to-mini', (e.to || []).map((t) => h('span.to-tag', { style: { '--seat': seatColor(t) } }, '→ ' + store.label(t)))) : null,
        !me ? h('div.j-who', who) : null, b, extra));
    return row;
  }
  /** Where a message of yours stands while the seat it went to is still busy: waiting for that seat's turn to end
   *  (queued), or already handed to the running turn (injected). What each is called is data (words.msg). */
  function deliveryOf(e) {
    if (e.from !== HUMAN) return null;
    return store.deliveryState?.(e.seq) || null;
  }
  // A seat that asks the very same question again (it re-asks when the first went unanswered) shows it once: only
  // the newest copy is open here, and answering it closes the older copies too.
  const askKey = (e) => JSON.stringify([e.from, String(e.text || '').trim()]);
  const openAsksToYou = () => (store.state?.asks || []).filter((a) => a.state === 'open' && a.from !== HUMAN && (a.to || []).includes(HUMAN));
  function newestOpenAsks() {
    const m = new Map();
    for (const a of openAsksToYou()) { const k = askKey(a); if (!m.has(k) || m.get(k).seq < a.seq) m.set(k, a); }
    return m;
  }
  const isOpenAsk = (e) => e.kind === 'ask' && e.from !== HUMAN && (e.to || []).includes(HUMAN) && stateOf(e) === 'open' &&
    (S.idx ? S.idx.asks : newestOpenAsks()).get(askKey(e))?.seq === e.seq;
  /** The answer field under an open question. What is typed survives repaints (kept per question in S.askDrafts),
   *  and sending answers the asker as a reply to that question. */
  function answerField(e) {
    const inp = h('input.ask-input', { spellcheck: false, disabled: store.archived, value: S.askDrafts.get(e.seq) || '',
      placeholder: '回答…', dataset: { seq: e.seq } });
    const sendBtnA = h('button.ngo-btn.primary.ask-send', { type: 'button', disabled: store.archived }, icon('send', 16), h('span', '回答'));
    let submitting = false;
    const sid = store.sid, api = store.api;
    const go = async () => {
      if (submitting || store.archived || store.sid !== sid) return;
      const text = inp.value.trim();
      if (!text) { inp.focus(); return; }
      submitting = true;
      inp.disabled = true; sendBtnA.disabled = true;
      try {
        await api.say({ to: [e.from], text, re: e.seq });
        if (store.sid !== sid) return;
        S.askDrafts.delete(e.seq); inp.value = '';
        for (const old of openAsksToYou()) if (old.seq < e.seq && askKey(old) === askKey(e)) await api.mark({ re: old.seq, op: 'dismiss' });
      }
      catch (err) { if (store.sid === sid) toast(err.message, 'bad'); }
      finally {
        submitting = false;
        if (store.sid === sid) { inp.disabled = store.archived; sendBtnA.disabled = store.archived; }
      }
    };
    sendBtnA.onclick = go;
    inp.addEventListener('input', () => { if (inp.value) S.askDrafts.set(e.seq, inp.value); else S.askDrafts.delete(e.seq); });
    inp.addEventListener('keydown', (ev) => { if (ev.key === 'Enter' && !ev.isComposing && ev.keyCode !== 229) { ev.preventDefault(); go(); } });
    return h('div.ask-a', inp, sendBtnA);
  }
  /** Who wrote a reply, as of the turn that wrote it. A seat whose name only mirrors its model is shown under the
   *  model that actually answered that turn, so switching models later does not rename earlier replies. */
  function whoOf(id, tid) {
    const s = store.seat(id);
    if (!s || !tid || !labelFollowsModel(store.adapters, s)) return store.label(id);
    const t = store.turnById(tid);
    return (t?.model && modelName(store.adapters, t.harness, t.model)) || store.label(id);
  }
  function avatarFor(id, name) {
    const a = avatar(id, name || store.label(id), { size: 28 });
    if (store.seat(id)) { seatTip(a, store, id); a.onclick = () => toggleSeat(id, a); }
    return a;
  }

  const hasContent = (e) => replyToYou(e) || failedOf(e) || (e.text && e.text.trim()) ||
    (e.refs || []).length || markerCount(e) || proposalsFor(e.seq).length;
  /* ---------------------------------------------------------------- 黑板: the log itself, in seq order */
  const boardItems = () => store.entries.filter((e) => e.kind !== 'mark');
  function boardStates() {
    const m = new Map();
    for (const k of ['pins', 'asks', 'worklog', 'notes', 'proposals']) for (const x of store.state?.[k] || []) m.set(x.seq, x.propose_state || x.state || m.get(x.seq) || null);
    return m;
  }
  function boardRow(e, states) {
    const kind = e.kind || 'msg';
    const st = states.get(e.seq) ?? e.state ?? null;
    const to = e.to || [];
    const text = shown(e) || e.text || '';
    const seqBtn = h('button.bb-seq', '#' + e.seq);
    seqBtn.onclick = () => ui.inspectJSON?.(`黑板 › #${e.seq}`, e);
    tip(seqBtn, () => kv([['seq', e.seq], ['ts', fmtTime(e.ts)], ['kind', kind], e.re != null ? ['re', '#' + e.re] : null, e.data?.turn ? ['turn', e.data.turn] : null, (e.data?.signals || []).length ? ['signals', e.data.signals.join(' ')] : null]), { delay: 300 });
    const who = whoOf(e.from, e.data?.turn);
    const av = avatar(e.from, who, { size: 18 });
    if (store.seat(e.from)) { seatTip(av, store, e.from); av.onclick = () => toggleSeat(e.from, av); }
    const liveNow = e.data?.live && store.turnById(e.data.turn)?.status === 'running';
    const textEl = receiptCard(e, ui) || h(`div.bb-text${S.open.has(e.seq) ? '.full' : ''}`, text);
    if (!receiptOf(e)) textEl.onclick = () => { if (String(getSelection?.() || '')) return; if (S.open.has(e.seq)) S.open.delete(e.seq); else S.open.add(e.seq); textEl.classList.toggle('full'); };
    // a proposal's state is its own (open / done / dismissed); everything else is named by its kind (words.js)
    const wk = e.data?.propose ? 'propose' : kind;
    const keys = opsFor(store, wk, st).map((o) => opKey(o, async (op, b) => {
      b.disabled = true;
      try { await store.api.mark({ re: e.seq, op: op.op, ...(op.run ? { run: true } : {}) }); } catch (err) { toast(err.message, 'bad'); b.disabled = store.archived; }
    }, { disabled: store.archived }));
    const refs = (e.refs || []).filter(Boolean);
    const reBtn = e.re != null ? h('button.bb-link', '↩ #' + e.re) : null;
    if (reBtn) reBtn.onclick = () => flashRow(e.re);
    const turnBtn = e.data?.turn ? h('button.bb-link.bb-turn', e.data.turn) : null;
    if (turnBtn) { turnBtn.onclick = () => ui.inspectTurn?.(e.data.turn, 'prompt'); tip(turnBtn, () => h('div.tip-text', '打开这个回合的检查器')); }
    const foot = refs.length || reBtn || turnBtn || keys.length
      ? h('div.bb-foot', refs.map((r) => refChip(r, false)), reBtn, turnBtn, h('span.grow'), keys.length ? h('span.bb-keys', keys) : null) : null;
    const failed = failedOf(e);
    return h(`div.bb-row.k-${kind === 'msg' ? 'msg' : 'other'}${st ? '.s-' + st : ''}${liveNow ? '.livenow' : ''}${e.from === HUMAN ? '.me' : ''}${failed ? '.failed' : ''}`,
      { dataset: { seq: e.seq, kind, from: e.from }, style: { '--seat': seatColor(e.from) } },
      h('div.bb-head', seqBtn, av, h('span.bb-name', who),
        to.length ? h('span.bb-arrow', '→') : null,
        to.map((t) => h('span.to-tag', { style: { '--seat': t === '*' ? 'var(--ngo-ink-purple)' : seatColor(t) } }, t === '*' ? '全场' : store.label(t))),
        // kind + state travel together: on a narrow column they wrap as one unit, still right-aligned
        kind !== 'msg' || st || failed ? h('span.bb-tags', kind !== 'msg' ? h('span.bb-kind', kind) : null, st ? h(`span.bb-state.s-${st}`, stateWord(store, wk, st)) : null,
          failed ? h('span.bb-state.s-failed', STATUS_WORD[replyStatus(e)] || '出错') : null) : null),
      (text || !failed) ? textEl : null, failed ? errBar(e) : null, foot);
  }
  function flashRow(seq) {
    const el = flow.querySelector(`.bb-row[data-seq="${seq}"]`);
    if (!el) { ui.inspectJSON?.(`黑板 › #${seq}`, store.entries.find((x) => x.seq === seq) || { seq }); return; }
    S.atBottom = false; toBottom.hidden = false; // a deliberate jump: the view stops following the newest entry
    el.scrollIntoView({ block: 'center' });
    el.classList.remove('ngo-shake'); void el.offsetWidth; el.classList.add('ngo-shake');
  }
  function paintBoard() {
    const all = boardItems();
    const items = all.slice(-S.boardLimit);
    const states = S.states || boardStates();
    const who = store.identity; // rows show seat names (writer, recipients): part of what a drawn row depends on
    const want = 'board|' + all.length + '|' + items.map((e) => e.seq + ':' + (states.get(e.seq) ?? '') + (e.data?.live && store.turnById(e.data.turn)?.status === 'running' ? '*' : '')).join(',') + '|' + store.archived + '|' + who;
    if (flow.dataset.sig === want) return;
    const was = S.atBottom;
    const older = all.length - items.length;
    const more = older > 0 ? h('button.ngo-btn.dashed.bb-more', { onclick: () => { S.boardLimit += 300; flow.dataset.sig = ''; S.atBottom = false; paintBoard(); } }, `更早的 ${older} 条`) : null;
    // a row is drawn once and kept while its state is the same: a new entry adds one row instead of redrawing 300
    const rows = items.map((e) => {
      const k = (states.get(e.seq) ?? '') + (e.data?.live && store.turnById(e.data.turn)?.status === 'running' ? '*' : '') + '|' + store.archived + '|' + who;
      const c = S.rows.get(e.seq);
      if (c && c.k === k) return c.el;
      const el = boardRow(e, states);
      S.rows.set(e.seq, { k, el });
      return el;
    });
    place(more ? [more, ...rows] : rows, items.length ? null : emptyChat);
    flow.dataset.sig = want;
    if (was) stick();
  }
  /** The switch itself: how many entries the board holds, and a dot when something landed there that the
   *  conversation view does not show (seat-to-seat traffic, decisions, pins) since the board was last looked at. */
  function paintMode() {
    const all = boardItems();
    boardN.textContent = all.length ? String(all.length) : '';
    if (S.mode === 'board') S.boardSeen = lastSeq();
    const fresh = all.filter((e) => e.seq > S.boardSeen);
    if (!fresh.length) { boardTab.querySelector('.cm-dot').hidden = true; return; }
    S.states = boardStates();
    try { boardTab.querySelector('.cm-dot').hidden = S.mode === 'board' || !withIdx(() => fresh.some((e) => !(visible(e) && hasContent(e)))); }
    finally { S.states = null; }
  }

  /** Put these nodes in the flow, moving what is already there instead of rebuilding it; only new ones are appended
   *  when the old list is a prefix (the usual case: one more message). */
  function place(nodes, empty) {
    if (!nodes.length) { fill(flow, empty()); return; }
    const cur = flow.children;
    if (cur.length <= nodes.length && [...cur].every((c, i) => c === nodes[i])) flow.append(...nodes.slice(cur.length));
    else flow.replaceChildren(...nodes);
  }

  function paintFlow() {
    S.states = boardStates(); // one reduction per paint, shared by every visibility test below
    try {
      if (S.mode === 'board') { withIdx(paintBoard); return; }
      withIdx(() => {
        // a run of turns that failed the same way is one line with a count, not a column of the same line
        const runs = new Map();
        const items = store.entries.filter((e) => visible(e) && hasContent(e)).filter((e, i, all) => {
          const times = runs.get(e.seq) || 1;
          const again = all[i + 1] && sameFailure(e, all[i + 1]);
          runs.set(again ? all[i + 1].seq : e.seq, times + (again ? 1 : 0));
          return !again;
        });
        const active = recipient() || '';
        // everything a bubble shows besides its own immutable entry; a bubble whose key is unchanged is reused as is
        const who = store.identity; // a bubble names its writer and, for my own messages, the seats it went to
        const keyOf = (e) => [e.seq, replyToYou(e) && emptyReply(e) ? '-' : '', isOpenAsk(e) ? '?' : '', deliveryOf(e) || '',
          proposalsFor(e.seq).map((p) => p.seq).join('.'), who, whoOf(e.from, e.data?.turn), store.archived ? 'A' : ''].join('|');
        const keys = items.map((e) => keyOf(e) + '|' + runs.get(e.seq));
        // the view's name is part of the signature: switching back from 黑板 always repaints, even with no messages
        const want = 'chat|' + keys.join(',') + '|' + active + '|' + (items.length ? '' : modelSig(active)) + '|' + (S.optSend ? S.optSend.id : '');
        if (flow.dataset.sig === want) return;
        const was = S.atBottom;
        const typing = document.activeElement?.closest?.('.chat-flow .ask-input');
        const caret = typing ? [typing.dataset.seq, typing.selectionStart, typing.selectionEnd] : null;
        const nodes = items.map((e, i) => {
          const c = S.bubbles.get(e.seq);
          if (c && c.k === keys[i]) return c.el;
          const el = bubble(e, runs.get(e.seq));
          S.bubbles.set(e.seq, { k: keys[i], el });
          return el;
        });
        if (S.optSend) {
          nodes.push(h('div.jrow.me.opt', { dataset: { opt: S.optSend.id } },
            h('div.jcol', h('div.bubble.me.optimistic', S.optSend.text || '…'), h('div.b-deliv', '发送中…'))));
        }
        place(nodes, emptyChat);
        flow.dataset.sig = want;
        if (caret) { const again = flow.querySelector(`.ask-input[data-seq="${caret[0]}"]`); if (again && document.activeElement !== again) { again.focus(); again.setSelectionRange(caret[1], caret[2]); } }
        if (was) stick();
      });
    } finally { S.states = null; }
  }
  const modelSig = (id) => { const s = store.seat(id); return s ? [s.label, s.harness, s.model, s.effort, s.access, s.cwd].join('/') : ''; };
  function emptyChat() {
    const id = recipient();
    const s = id ? store.seat(id) : null;
    if (!s) return h('div.chat-empty');
    return h('div.chat-empty', { style: { '--seat': seatColor(id) } },
      h('div.ce-head', avatar(id, s.label, { size: 40 }),
        h('div.ce-name', '开始协作')));
  }

  /* ---------------------------------------------------------------- live turn bubbles (turns that answer me) */
  // Rows are kept per turn and updated in place, so the stop key under a streaming reply stays clickable and a
  // selection inside the text survives the next chunk.
  function patchMarkdown(host, body) {
    if (!body) { fill(host); return; }
    const next = renderMarkdown(body);
    const nextKids = [...next.children];
    const curMd = host.firstElementChild;
    if (!curMd || !curMd.classList.contains('md')) { fill(host, next); return; }
    const curKids = [...curMd.children];
    // Preserve completed leading blocks (preserving user selections & copy buttons) and only replace the growing tail.
    let keep = 0;
    const limit = Math.max(0, Math.min(curKids.length, nextKids.length) - 1);
    while (keep < limit && curKids[keep].outerHTML === nextKids[keep].outerHTML) keep++;
    for (let i = curKids.length - 1; i >= keep; i--) curKids[i].remove();
    curMd.append(...nextKids.slice(keep));
  }
  function liveRow(L) {
    let R = S.liveRows.get(L.id);
    if (R) return R;
    const textHost = h('div.live-text');
    const errHost = h('div.live-err', { hidden: true });
    const stallHost = h('div.stall-chip', { hidden: true });
    const strip = h('div.work-strip');
    const stop = h('button.live-stop', { type: 'button' }, h('i.sq'), '停止');
    stop.onclick = (e) => { e.stopPropagation(); stop.disabled = true; ui.stopTurn(L.seat, L.id); };
    tip(stop, () => h('div.tip-text', '立刻打断这个回合'));
    // the numbers behind the strip (how much it holds in mind, how much of that was already cached) are a hover away
    tip(strip, () => { const u = S.liveRows.get(L.id)?.usage; return u ? kv([['上下文', fmtNum(u.ctx)], ['缓存命中', u.hit == null ? '—' : u.hit + '%']]) : null; });
    const b = h('div.bubble.live', textHost, errHost, stallHost, h('div.live-foot', strip, stop));
    const avHost = h('span.live-av');
    const whoEl = h('div.j-who');
    const el = h('div.jrow.live', { dataset: { turn: L.id } }, avHost, h('div.jcol', whoEl, b));
    R = { el, b, textHost, errHost, stallHost, strip, stop, avHost, whoEl, who: null, body: null, err: null, stallSig: '', av: null, stripSig: '' };
    S.liveRows.set(L.id, R);
    return R;
  }
  function paintLive() {
    const want = [];
    const active = recipient();
    const settledTurns = new Set((store.entries || []).filter((e) => e.data?.turn && !e.data?.live).map((e) => e.data.turn));
    for (const L of store.live.values()) {
      // 沟通 shows the turns that answer me (or the seat I am talking to); 黑板 shows every turn in flight
      const toMe = S.mode === 'board' || (L.reply_to || []).includes(HUMAN) || L.trigger_from === HUMAN || L.seat === active || (L.trigger_from == null && L.seat === store.root);
      if (!toMe || settledTurns.has(L.id) || ['done', 'failed', 'stopped', 'timeout'].includes(L.status)) continue;
      const R = liveRow(L);
      const body = store.shown(L.text, L.seat);
      const queued = L.status === 'queued';
      const waitWs = L.status === 'waiting_workspace';
      if (R.body !== body) {
        R.body = body;
        patchMarkdown(R.textHost, body);
        R.textHost.hidden = !body;
      }
      if (R.err !== (L.error || '')) { R.err = L.error || ''; R.errHost.textContent = R.err; R.errHost.hidden = !R.err; }
      const slot = store.seatSlotStatus?.(L.seat) || null;
      const blockTxt = slot && slot.rank <= 40 ? (slot.detail || slot.text) : '';
      const stallSig = (slot && slot.rank <= 20 ? 'bad:' : 'warn:') + blockTxt;
      if (R.stallSig !== stallSig) {
        R.stallSig = stallSig;
        R.stallHost.hidden = !blockTxt;
        R.stallHost.classList.toggle('bad', !!(slot && slot.rank <= 20));
        R.stallHost.textContent = blockTxt;
      }
      let metaText = '';
      let planned = null; // a plan with a known length is drawn as cells; metaText still carries it for the repaint key
      if (!slot || slot.rank > 40) {
        if (slot && slot.rank === 50) metaText = slot.text;
        else if (L.plan && (L.plan.total || L.plan.current)) {
          metaText = L.plan.total ? `计划 ${L.plan.done ?? 0}/${L.plan.total}` : `计划 ${String(L.plan.current).slice(0, 24)}`;
          if (L.plan.total) planned = L.plan;
        }
      }
      if (L.callUsage) {
        const u = L.callUsage;
        const ctx = Number(u.ctx_tokens ?? (Number(u.input || u.input_tokens || 0) + Number(u.cache_read || u.cache_read_tokens || 0) + Number(u.cache_write || u.cache_write_tokens || 0)));
        const cr = Number(u.cache_read ?? u.cache_read_tokens ?? 0);
        R.usage = ctx > 0 ? { ctx, hit: cr > 0 ? Math.round((cr / ctx) * 100) : null } : null;
      }
      const doing = queued || waitWs ? '' : store.doing(L);
      // the name follows the seat while the turn runs: a seat renamed mid-turn is not left under its old name
      const who = whoOf(L.seat, L.id);
      if (R.who !== who) { R.who = who; R.whoEl.textContent = who; }
      const avKey = (queued || waitWs ? 'q' : 'r') + '|' + who;
      if (R.av !== avKey) { R.av = avKey; fill(R.avHost, avatar(L.seat, who, { size: 28, running: !queued && !waitWs })); }
      R.strip.style.setProperty('--seat', seatColor(L.seat));
      const waitText = waitWs ? store.waitingPhrase(L.waiting_on) : '';
      const stripSig = `${L.status}|${L.tools.length}|${L.tools.length && L.tools[L.tools.length - 1].done}|${L.tools.some((x) => x.subagent)}|${doing}|${metaText}|${waitText}`;
      if (R.stripSig !== stripSig) {
        R.stripSig = stripSig;
        fill(R.strip,
          queued || waitWs ? null : toolCells(L.tools, { ahead: Math.max(2, 6 - L.tools.length), tipFor: (t) => kv([['tool', t.name || '—'], ['', t.text || '']]) }),
          queued ? [icon('hourglass', 16), h('span.ws-wait', '排队等待中')]
            : waitWs ? [icon('hourglass', 16), h('span.ws-wait', waitText)]
              : [typing(), doing ? h('span.ws-wait', doing) : null, planned ? planCells(planned) : metaText ? h('span.ws-meta', metaText) : null]);
      }
      R.stop.disabled = store.archived;
      want.push(R.el);
    }
    for (const [tid, R] of S.liveRows) if (!want.includes(R.el)) { R.el.remove(); S.liveRows.delete(tid); }
    const cur = [...liveBox.children];
    if (cur.length !== want.length || cur.some((x, i) => x !== want[i])) fill(liveBox, want);
    if (S.atBottom) stick();
  }

  /* ---------------------------------------------------------------- open questions to `you` */
  // Each question stays where it was asked, with its answer field under it (bubble). The composer bar only carries a
  // one-line key with the count; clicking it brings the oldest open question into view and puts the caret in it.
  function paintAskChip() {
    const asks = [...newestOpenAsks().values()].sort((x, y) => x.seq - y.seq);
    askChip.hidden = !asks.length;
    if (!asks.length) return;
    const label = `${asks.length} 个问题待回答`;
    if (askChip.textContent !== label) fill(askChip, h('span.bang.sm', '!'), h('span', label));
    askChip.onclick = () => {
      if (S.mode !== 'chat') setMode('chat');
      requestAnimationFrame(() => {
        const field = flow.querySelector(`.ask-input[data-seq="${asks[0].seq}"]`);
        if (!field) return;
        S.atBottom = false; toBottom.hidden = false; // a deliberate jump: the view stops following the newest entry
        field.closest('.jrow')?.scrollIntoView({ block: 'center' });
        field.focus();
      });
    };
  }

  /* ---------------------------------------------------------------- composer */
  const busySeat = (id) => {
    const t = store.topoSeat(id);
    return IN_FLIGHT.has(t?.status) || [...store.live.values()].some((L) => L.seat === id && IN_FLIGHT.has(L.status));
  };
  let lastSendSig = '';
  function paintSendBtn() {
    const busyNow = !store.archived && busySeat(recipient());
    stopBtn.hidden = !busyNow;
    stopBtn.disabled = store.archived || !busyNow;
    sendBtn.classList.toggle('busy', S.sending);
    const hasDraft = !!input.value.trim() || S.refs.length > 0;
    sendBtn.disabled = store.archived || S.sending || !hasDraft;
    const sig = `${sendBtn.disabled}|${S.sending}`;
    if (lastSendSig !== sig) {
      lastSendSig = sig;
      sendBtn.setAttribute('aria-label', '发送');
    }
  }
  stopBtn.onclick = () => {
    const id = recipient();
    const t = store.topoSeat(id);
    const tid = t?.running_turn || [...store.live.values()].find((L) => L.seat === id && IN_FLIGHT.has(L.status))?.id;
    ui.stopTurn(id, tid);
  };
  tip(stopBtn, () => h('div.tip-text', '停止当前回合（Esc）。你已经发出、还在排队的消息会接着发给它'));
  // Esc in the message box stops the seat you are talking to, as in each vendor's own app
  input.addEventListener('keydown', (ev) => {
    if (ev.key !== 'Escape' || ev.isComposing || stopBtn.hidden || stopBtn.disabled) return;
    ev.preventDefault();
    stopBtn.onclick();
  });
  tip(sendBtn, () => h('div.tip-text', '发送'));
  let lastCompSig = '';
  function paintComposer() {
    const to = recipient();
    const s = to ? store.seat(to) : null;
    const isRoot = to === store.root;
    const ad = s ? (store.adapters?.[s.harness] || {}) : {};
    const plan = s ? effortPlan(ad, s.model, s.effort) : null;
    const offered = plan ? plan.tiers : [];
    const effVal = plan ? plan.current : '';
    const refSig = S.refs.map((r) => `${r.path || r.url || r.image || ''}:${r.step || ''}`).join(',');
    const sig = JSON.stringify([to, isRoot, s?.label, s?.harness, s?.model, effVal, offered.join(','), store.archived, refSig]);
    if (lastCompSig !== sig) {
      lastCompSig = sig;
      dirBar.hidden = !s || isRoot;
      if (s && !isRoot) {
        fill(dirBar, h('span.cd-dot', { style: { background: seatColor(to) } }), h('span.cd-t', `定向：${store.label(to)}`),
          h('button.cd-x', { type: 'button', onclick: () => setRecipient(null) }, '× 回到主控'));
      } else fill(dirBar);
      compBox.classList.toggle('readonly', store.archived);
      input.disabled = store.archived;
      addBtn.disabled = store.archived;
      modelBtn.disabled = store.archived || !s;
      input.placeholder = store.archived ? '会话已归档（只读）' : (s ? `给 ${store.label(to)} 发消息...` : '发消息…');
      if (s) {
        fill(modelBtn, h('span.cp-t', modelName(store.adapters, s.harness, s.model) || '选择模型'), h('span.caret-t', '▾'));
        const showEff = offered.length > 0 || !!effVal;
        effortBtn.hidden = !showEff;
        if (showEff) {
          fill(effortBtn, h('span.cp-t', effVal || '默认'), h('span.caret-t', '▾'));
          effortBtn.disabled = store.archived;
        }
      } else {
        fill(modelBtn, h('span.cp-t', '—'));
        effortBtn.hidden = true;
      }
      fill(quotes, S.refs.map((r) => refChip(r, true, () => { S.refs = S.refs.filter((x) => x !== r); paintComposer(); ui.stage?.pushAnnotations(); })));
      quotes.hidden = !S.refs.length;
    }
    paintSendBtn();
  }
  modelBtn.onclick = (e) => { e.stopPropagation(); openPicker(recipient(), modelBtn); };
  tip(modelBtn, () => { const s = store.seat(recipient()); const eff = s ? effortOfModel(store.adapters?.[s.harness], s.model, s.effort) : ''; return s ? kv([['厂商', store.adapters?.[s.harness]?.vendor || s.harness], ['模型', s.model || '（默认）'], ['档位', eff || '（默认）']], '切换模型') : null; });
  effortBtn.onclick = (e) => {
    e.stopPropagation();
    const id = recipient();
    const s = store.seat(id);
    if (!s || store.archived) return;
    const plan = effortPlan(store.adapters?.[s.harness], s.model, s.effort);
    const item = (tier, word) => ({ node: h('span', word), on: tier === plan.current, act: () => applySwitch(id, { harness: s.harness, ...plan.pick(tier) }) });
    ui.menu(effortBtn, [...(plan.hasDefault ? [item('', '默认')] : []), ...plan.tiers.map((x) => item(x, x))]);
  };
  tip(effortBtn, () => h('div.tip-text', '推理档位'));

  /** What a seat's reply points at, drawn when it can be drawn. The browser decides whether the file is a picture
   *  (its chip comes back when it is not), so nothing here goes by file names. */
  function refShot(r) {
    if (!r.path || r.image_url || r._thumb) return refChip(r, false);
    const shot = h('img.ref-shot', { src: store.api.fsUrl(r.path, r.step ?? 'live'), alt: '', loading: 'lazy' });
    tip(shot, () => kv([['文件', r.path]], '点击在舞台上打开'));
    shot.onclick = () => ui.openRef(r);
    shot.onerror = () => shot.replaceWith(refChip(r, false));
    return shot;
  }
  function refChip(r, removable, onRemove) {
    const name = r._name || basename(String(r.path || r.url || r.image || ''));
    const chip = h('span.ref-chip', r.image_url || r._thumb ? h('img.ref-thumb', { src: r._thumb || r.image_url, alt: '' }) : h('span.ref-pin'),
      h('span.ref-name', name), removable ? h('button.ref-x', { type: 'button', onclick: (ev) => { ev.stopPropagation(); onRemove(); } }, '×') : null);
    tip(chip, () => kv([['文件', r.path || r.url], ['步骤', r.step ?? '实时'], r.lens ? ['插件', r.lens] : null, r.locator ? ['位置', r.locator] : null, r.excerpt ? ['摘录', r.excerpt.slice(0, 120)] : null, r.note ? ['批注', r.note] : null, r.image ? ['截图', r.image] : null], '点击在舞台上打开'));
    chip.onclick = () => ui.openRef(r);
    return chip;
  }
  function addRef(r) { S.refs.push(r); paintComposer(); input.focus(); ui.stage?.pushAnnotations(); }

  /** Upload files (picked, pasted or dropped) and attach them to the draft as references. */
  async function attachFiles(files) {
    const list = [...(files || [])].filter(Boolean);
    if (!list.length || store.archived) return;
    const sid = store.sid, api = store.api;
    for (const f of list) {
      if (store.sid !== sid) return;
      const isImg = /^image\//.test(f.type || '');
      const name = f.name && f.name !== 'image.png' ? f.name : `paste-${Date.now()}.${(f.type || 'image/png').split('/')[1] || 'png'}`;
      try {
        const bytes = new Uint8Array(await f.arrayBuffer());
        if (store.sid !== sid) return;
        const up = await api.upload(name, bytes, f.type || 'application/octet-stream');
        if (store.sid !== sid) return;
        if (!up?.path) { toast('这个内核不支持上传附件', 'warn'); return; }
        const ref = { path: up.path, _name: name };
        if (isImg) { ref.image = up.path; ref._thumb = URL.createObjectURL(f); }
        S.refs.push(ref);
        paintComposer();
      } catch (e) { if (store.sid === sid) toast(`附件上传失败：${e.message}`, 'bad'); }
    }
    if (store.sid === sid) input.focus();
  }
  addBtn.onclick = () => fileIn.click();
  fileIn.onchange = () => { const fs = [...fileIn.files]; fileIn.value = ''; attachFiles(fs); };
  input.addEventListener('paste', (ev) => {
    const files = [...(ev.clipboardData?.items || [])].filter((it) => it.kind === 'file').map((it) => it.getAsFile()).filter(Boolean);
    if (!files.length) return;
    ev.preventDefault();
    attachFiles(files);
  });
  root.addEventListener('dragover', (ev) => { if ([...(ev.dataTransfer?.types || [])].includes('Files')) { ev.preventDefault(); compBox.classList.add('dropping'); } });
  root.addEventListener('dragleave', (ev) => { if (!root.contains(ev.relatedTarget)) compBox.classList.remove('dropping'); });
  root.addEventListener('drop', (ev) => { compBox.classList.remove('dropping'); if (ev.dataTransfer?.files?.length) { ev.preventDefault(); attachFiles(ev.dataTransfer.files); } });

  async function send() {
    if (S.sending) return; // one send at a time: a double Enter never posts the same draft twice
    const draft = input.value;
    const text = draft.trim();
    if (!text && !S.refs.length) { input.focus(); return; }
    const sid = store.sid, api = store.api;
    const to = recipient();
    if (!to || !store.seat(to)) return;
    const sent = S.refs.slice();
    const refs = sent.map(({ _thumb, _name, ...r }) => r);
    S.sending = true;
    S.optSend = { id: 'opt-' + Date.now(), text };
    input.value = '';
    store.setDraft(to, '', sid);
    S.refs = S.refs.filter((x) => !sent.includes(x));
    autosize(); paintComposer(); paintFlow(); stick(true);
    try {
      const r = await api.say({ to: [to], text, refs });
      if (store.sid !== sid) return;
      S.optSend = null;
      paintFlow();
      const errs = (r.turns || []).filter((t) => t && t.error);
      if (errs.length) toast(errs.map((t) => t.error).join('；'), 'warn');
      stick(true);
    } catch (err) {
      if (store.sid !== sid) {
        const prevSaved = store.getDraft(to, sid);
        store.setDraft(to, prevSaved ? draft + '\n' + prevSaved : draft, sid);
        return;
      }
      S.optSend = null;
      if (!input.value) input.value = draft;
      else input.value = draft + (input.value ? '\n' + input.value : '');
      store.setDraft(to, input.value, sid);
      for (const r of sent) if (!S.refs.includes(r)) S.refs.push(r);
      autosize(); paintComposer(); paintFlow();
      toast(`发送失败：${err.message}`, 'bad');
    } finally { S.sending = false; if (store.sid === sid) paintSendBtn(); }
  }
  sendBtn.onclick = () => send();
  input.addEventListener('keydown', (ev) => { if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing && ev.keyCode !== 229) { ev.preventDefault(); send(); } });
  let prevAutoLen = -1;
  const autosize = () => {
    const val = input.value;
    if (!val && prevAutoLen === 0) return;
    prevAutoLen = val.length;
    input.style.height = 'auto';
    input.style.height = Math.min(160, Math.max(38, input.scrollHeight + 2)) + 'px';
  };
  input.addEventListener('input', () => { store.setDraft(recipient(), input.value); autosize(); paintSendBtn(); });
  autosize();

  /* ---------------------------------------------------------------- scrolling: newest message always reachable */
  // Only a person's own scrolling may unstick the view; reflow (fonts, images, the tray growing) never does.
  function stick(force) { if (force) S.atBottom = true; scroll.scrollTop = scroll.scrollHeight; toBottom.hidden = true; }
  let intent = 0;
  scroll.addEventListener('wheel', (ev) => {
    intent = Date.now();
    if (ev.deltaY < 0) { S.atBottom = false; toBottom.hidden = false; }
  }, { passive: true });
  for (const ev of ['pointerdown', 'keydown', 'touchstart']) scroll.addEventListener(ev, () => { intent = Date.now(); }, { passive: true });
  scroll.addEventListener('scroll', rafThrottle(() => {
    const near = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 24;
    if (near) S.atBottom = true;
    else if (Date.now() - intent < 1200) S.atBottom = false;
    else if (S.atBottom) stick();
    toBottom.hidden = S.atBottom;
  }));
  const ro = new ResizeObserver(() => { if (S.atBottom) stick(); });
  ro.observe(scroll); ro.observe(flow); ro.observe(liveBox);

  const all = () => { paintHead(); paintFlow(); paintLive(); paintAskChip(); paintComposer(); paintMode(); };
  store.on('state', all);
  store.on('entry', () => { S.optSend = null; paintFlow(); paintMode(); });
  store.on('entries', () => { S.optSend = null; paintFlow(); paintMode(); });
  store.on('session-switched', () => {
    S.to = null; S.refs = []; S.optSend = null; S.bubbles.clear(); S.rows.clear(); S.liveRows.clear(); S.askDrafts.clear();
    S.boardSeen = lastSeq(); flow.dataset.sig = ''; lastCompSig = ''; lastSendSig = '';
    input.value = store.getDraft(recipient());
    autosize(); all(); stick(true);
  });
  // Live events come many times a second while seats stream. The flow only shows from them where your messages
  // stand (queued / handed to the running turn), so it repaints only when that changed: running the flow's checks
  // on every chunk kept a busy 1000-entry session's window at 84% CPU (2026-11-30).
  let liveSig = '';
  const flowLiveSig = () => [...(store.live?.values?.() || [])].map((L) => L.id + ':' + L.status + ':' + [...(L.injections || [])].map(([k, v]) => k + '=' + v.state).join('.')).join(',');
  store.on('live', rafThrottle(() => {
    paintLive(); paintHead(); paintSendBtn();
    const sig = flowLiveSig();
    if (sig !== liveSig) { liveSig = sig; paintFlow(); }
  }));
  all();
  if (store.params?.get('view') === 'board') setMode('board');
  return { paint: all, head };
}
