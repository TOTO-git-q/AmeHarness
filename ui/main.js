// AmeHarness workbench · boot + layout. One window chrome (our title bar under the native caption buttons),
// one first-level view read left to right: 沟通 → 编排拓扑 → 舞台, tied together by real wires. The three columns can
// be resized with the two purple splitters (remembered per machine); the stage can fold into a narrow dock on the
// right, or widen to take most of the board.
import { h, fill, seatColor, icon, rafThrottle, clamp } from './util.js';
import { Store } from './store.js';
import { Api } from './api.js';
import { initChat } from './chat.js';
import { initTopo } from './topo.js';
import { initStage } from './stage.js';
import { initWires } from './wires.js';
import { initWindows, menu, findWin, onWinChange, toggleWindow, closeAll } from './windows.js';
import { tip } from './tip.js';
import { kv } from './seatviz.js';
import { toast } from './toast.js';
import { modelDisplay } from './modelpicker.js';
import * as W from './wins.js';
import { initInspector } from './inspector.js';
import { stateGroups } from './words.js';

const params = new URLSearchParams(location.search);
window.__HB_ERRORS = [];
window.addEventListener('error', (e) => window.__HB_ERRORS.push(String(e.message)));

async function pickSession() {
  if (params.get('session')) return params.get('session');
  const api = new Api(null);
  const list = await api.sessions().catch(() => []);
  const active = list.filter((s) => s.status !== 'archived');
  const pick = (active.length ? active : list).slice().sort((a, b) => String(b.last_ts || b.created || '').localeCompare(String(a.last_ts || a.created || '')))[0];
  return pick ? pick.id : null;
}

async function boot() {
  const app = document.getElementById('app');
  const ui = {
    openWindow: (name, origin, opts) => ui.store && W.open(name, ui.store, ui, origin, opts),
    openProviders: (providerId, origin) => toggleWindow('providers', () => ui.openWindow('providers', origin || null, { providerId })),
  };
  initWindows(document.getElementById('windows'));
  initInspector(document.getElementById('inspector'), ui);
  const titlebar = buildTitlebar(ui);
  const board = h('main#board.empty');
  const loading = h('div.no-session', h('div.ngo-box.ns-card',
    h('div.win-loading-msg', h('span.typing', h('i'), h('i'), h('i')), h('span', '正在加载工作台…'))));
  fill(app, titlebar.el, board);
  fill(board, loading);

  const sid = await pickSession();
  const store = new Store(sid, params);
  ui.store = store;
  const switchSession = store.switchSession.bind(store);
  if (!sid) {
    // no session at all: click to open the cabinet (create session / choose storage drive)
    const emptyBox = h('div.no-session',
      h('div.ngo-box.ns-card',
        h('img', { src: '/ui/img/folderopen.png', width: 64, height: 64, alt: '' }),
        h('div.ns-title', '还没有协作会话'),
        h('button.ngo-btn.primary.lg', { onclick: () => toggleWindow('newsession', () => ui.openWindow('newsession', emptyBox)) }, '+ 新建会话'),
        h('button.ngo-btn', { onclick: () => toggleWindow('sessions', () => ui.openWindow('sessions', emptyBox)) }, icon('folderopen', 16), '会话')));
    fill(board, emptyBox);
    titlebar.paint(null);
    const api = store.api, quotas = store.quotas;
    api.adapters().then((ads) => { if (!Object.keys(store.adapters).length) store.adapters = ads; });
    api.kitIndex().catch(() => null).then((index) => { store._kitIndex ??= index; });
    api.quotas(false).catch(() => null).then((rows) => { if (Array.isArray(rows) && store.quotas === quotas) store.quotas = rows; });
    api.hubInfo({ drives: false }).catch(() => null).then((info) => { store._hubInfo ??= info; });
    let mounting = false;
    store.switchSession = async (newSid) => {
      if (!newSid || mounting) return false;
      mounting = true;
      closeAll();
      delete window.__HB_READY;
      fill(board, loading);
      try {
        // The normal store switch updates the URL and boots the session with the warmed caches.
        if (!await mountWorkspace(newSid)) return false;
        delete store.switchSession;
        return true;
      } finally { mounting = false; }
    };
    window.__HB_READY = { ok: true, lens: null, step: null, error: null, empty: true };
    return;
  }

  await mountWorkspace(sid);

  async function mountWorkspace(targetSid) {
    try {
      if (targetSid === store.sid) await store.boot();
      else await switchSession(targetSid);
    } catch (e) {
      fill(board, h('div.no-session.ngo-box', icon('warning', 32), h('span', String(e.message || e))));
      window.__HB_READY = { ok: false, error: String(e.message || e) };
      return false;
    }

    const chatCol = h('section#chat.col');
    const topoCol = h('section#topo.col');
    const stageCol = h('section#stage.col');
    const split1 = h('div.col-splitter', { dataset: { k: '0' }, role: 'separator', 'aria-orientation': 'vertical' });
    const split2 = h('div.col-splitter', { dataset: { k: '1' }, role: 'separator', 'aria-orientation': 'vertical' });
    board.classList.remove('empty');
    fill(board, chatCol, split1, topoCol, split2, stageCol);

    /* ---------------------------------------------------------------- ui surface shared by modules */
    Object.assign(ui, {
      wires: () => {},
      openSeat: (id, origin, tab) => W.openSeatWin(store, ui, id, origin, tab),
      // a file anchor clicked anywhere opens on the stage — unfolding the stage first when it is folded away
      openRef: (ref) => { if (ui.layout?.collapsed) ui.layout.setCollapsed(false); ui.stage?.openRef(ref); },
      openBrowser: (opts = {}) => { ui.layout?.setCollapsed(false); ui.stage?.openBrowser?.(opts); },
      setRecipient: (id) => ui.chat?.setRecipient(id),
      pickSeat: (anchor, cb, cur) => menu(anchor, store.seats.map((s) => ({
        node: h('span.menu-seat', h('i.dot', { style: { background: seatColor(s.id) } }),
          h('span.ms-main', h('span.ms-name', s.label || s.id), h('small.ms-sub', modelDisplay(store.adapters, s.harness, s.model, s.effort)))),
        on: s.id === cur, act: () => cb(s.id) }))),
      stopTurn: async (seat, turn) => {
        try { await store.api.stop(seat, turn || null); toast(`已请求停止 ${store.label(seat)}`, 'ok', 2200); }
        catch (e) { toast(`停止失败：${e.message}`, 'bad'); }
      },
      menu,
      flashEntry: (seq) => {
        const el = document.querySelector(`.badge[data-seq="${seq}"], .sticky[data-seq="${seq}"]`);
        if (el) { el.scrollIntoView({ block: 'nearest' }); el.classList.remove('ngo-shake'); void el.offsetWidth; el.classList.add('ngo-shake'); }
        else ui.openWindow('ledger', null, { seq });
      },
      stageAnchor: (anchor, w) => ui.stage?.anchorHover(anchor, w),
      stageHint: (seat) => ui.stage?.hint(seat),
      stageReady: () => maybeReady(),
      stageModeChanged: () => { titlebar.paint(store); ui.wires(); },
    });

    let readySet = false;
    function maybeReady() {
      if (readySet) return;
      const st = window.__HB_STAGE_READY;
      if (!st) return;
      readySet = true;
      setTimeout(() => { ui.wires(); window.__HB_READY = { ...st, session: store.sid, caps: { ...store.api.caps } }; }, 250);
    }

    ui.layout = initLayout(board, [split1, split2], ui, store);
    initChat(chatCol, store, ui);
    initTopo(topoCol, store, ui);
    ui.stage = initStage(stageCol, store, ui);
    const draw = initWires(board, store, ui);
    ui.wires = rafThrottle(draw);
    ui.layout.onChange(() => { titlebar.paint(store); ui.wires(); });
    ui.layout.sync();
    titlebar.paint(store);
    store.on('state', () => { ui.layout.sync(); titlebar.paint(store); ui.wires(); });
    store.on('steps', () => { ui.layout.sync(); });
    // the wires read no live data; a live event only matters to them when a turn starts or ends (nodes and the rail can
    // move then). Redrawing them on every streamed chunk re-measured the whole page each frame (2026-11-30: 84% CPU)
    let liveTurns = '';
    let liveBlocked = -1;
    store.on('live', () => {
      const sig = [...store.live.values()].map((L) => L.id + ':' + L.status).join(',');
      if (sig !== liveTurns) { liveTurns = sig; ui.wires(); }
      const blk = store.blockedCount?.() ?? 0;
      if (blk !== liveBlocked) { liveBlocked = blk; titlebar.paint(store); }
      titlebar.paintStop(store);
    });
    store.on('targets', () => { ui.layout.sync(); titlebar.paint(store); });
    store.on('sessions', () => titlebar.paint(store));
    store.on('approvals', () => titlebar.paint(store));
    store.on('browser', () => titlebar.paint(store));
    store.on('v2', () => titlebar.paint(store));
    store.on('session-switched', () => {
      document.body.classList.toggle('archived', store.archived);
      ui.layout.sync();
      titlebar.paint(store);
      ui.wires();
    });
    store.on('conn', (c) => document.body.classList.toggle('offline', !c));
    document.body.classList.toggle('archived', store.archived);
    store.on('state', () => document.body.classList.toggle('archived', store.archived));

    // deep links: seat=<id> win=<name> inspect=<turn>
    setTimeout(() => {
      if (params.get('seat') && store.seat(params.get('seat'))) ui.openSeat(params.get('seat'), document.querySelector(`.node[data-seat="${CSS.escape(params.get('seat'))}"]`), params.get('tab'));
      if (params.get('win')) ui.openWindow(params.get('win'), null, {});
      if (params.get('inspect')) ui.inspectTurn?.(params.get('inspect'), 'prompt');
    }, 60);

    maybeReady();
    // Test hooks for the shell's own automated runs (drive scripts). Not left on the window otherwise: the object
    // holds the API client, and whatever is shown on the stage can reach this window.
    if (window.hbShell?.headless) window.__HB = { store, ui };
    return true;
  }
}

/* ---------------------------------------------------------------- column widths + stage fold / wide */
// Widths are shares of the board (CSS variables on #board); the stage takes what is left. Folded, the stage is a
// 34px dock and 沟通 / 拓扑 share the rest. A person's choice is kept in localStorage; with none the stage is open.
const LAYOUT_KEY = 'hb.layout.v2';
const DEF = { chat: 30, topo: 27, chatC: 54 };
function initLayout(board, splitters, ui, store) {
  let pref = null;
  try { pref = JSON.parse(localStorage.getItem(LAYOUT_KEY) || 'null'); } catch { pref = null; }
  const L = { chat: DEF.chat, topo: DEF.topo, chatC: DEF.chatC, stagePref: null, topoPref: null, wide: false, ...(pref && typeof pref === 'object' ? pref : {}) };
  const subs = new Set();
  const hasArtifacts = () => (store?.targets || []).length > 0 || (store?.topology?.artifacts || []).length > 0
    || (store?.steps || []).some((s) => !s.baseline && (s.files || []).length > 0);
  const hasWorkers = () => (store?.seats || []).length > 1;
  const isCollapsed = () => (L.stagePref === 'closed' ? true : L.stagePref === 'open' ? false : !hasArtifacts());
  const isTopoHidden = () => (hasWorkers() ? false : L.topoPref === 'open' ? false : true);
  const save = () => { try { localStorage.setItem(LAYOUT_KEY, JSON.stringify(L)); } catch { /* private mode */ } };
  function apply() {
    const collapsed = isCollapsed();
    const topoHidden = isTopoHidden();
    const solo = !hasWorkers() && collapsed && topoHidden;
    board.style.setProperty('--col-chat', L.chat + '%');
    board.style.setProperty('--col-topo', L.topo + '%');
    board.style.setProperty('--col-chat-c', L.chatC + '%');
    board.classList.toggle('stage-collapsed', collapsed);
    board.classList.toggle('stage-wide', !collapsed && !!L.wide);
    board.classList.toggle('topo-hidden', topoHidden);
    board.classList.toggle('solo-chat', solo);
  }
  // subscribers hear of it at once (a hidden window may hold animation frames back); the wires redraw on their frame
  const changed = () => { apply(); save(); for (const fn of subs) { try { fn(api); } catch (e) { console.warn('[layout]', e); } } ui.wires(); };
  splitters.forEach((sp) => {
    const k = Number(sp.dataset.k);
    tip(sp, () => h('div.tip-text', '拖动调整列宽，双击还原'), { delay: 600 });
    sp.addEventListener('pointerdown', (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      sp.setPointerCapture(e.pointerId);
      board.classList.add('col-dragging');
      const B = board.getBoundingClientRect();
      const mv = (ev) => {
        const x = ((ev.clientX - B.left) / B.width) * 100;
        if (L.wide) L.wide = false;
        if (isCollapsed() || isTopoHidden()) L.chatC = clamp(Math.round(x * 10) / 10, 26, 74);
        else if (k === 0) L.chat = clamp(Math.round(x * 10) / 10, 18, Math.min(52, 100 - L.topo - 22));
        else {
          const chatPx = document.getElementById('chat').getBoundingClientRect().width;
          const chatPct = (chatPx / B.width) * 100;
          L.topo = clamp(Math.round((x - chatPct) * 10) / 10, 16, Math.min(48, 100 - chatPct - 22));
        }
        apply();
        ui.wires();
      };
      const up = () => {
        sp.removeEventListener('pointermove', mv); sp.removeEventListener('pointerup', up); sp.removeEventListener('pointercancel', up);
        board.classList.remove('col-dragging');
        changed();
      };
      sp.addEventListener('pointermove', mv); sp.addEventListener('pointerup', up); sp.addEventListener('pointercancel', up);
    });
    sp.addEventListener('dblclick', () => {
      if (isCollapsed() || isTopoHidden()) L.chatC = DEF.chatC; else { L.chat = DEF.chat; L.topo = DEF.topo; }
      changed();
    });
  });
  const api = {
    get collapsed() { return isCollapsed(); },
    get topoHidden() { return isTopoHidden(); },
    get hasWorkers() { return hasWorkers(); },
    get wide() { return !isCollapsed() && !!L.wide; },
    setCollapsed(on) { L.stagePref = on ? 'closed' : 'open'; changed(); },
    setTopoHidden(on) { L.topoPref = on ? 'closed' : 'open'; changed(); },
    setWide(on) { L.wide = !!on; if (on) L.stagePref = 'open'; changed(); },
    toggle() { api.setCollapsed(!isCollapsed()); },
    toggleTopo() { api.setTopoHidden(!isTopoHidden()); },
    autoOpenStage() { if (L.stagePref === 'closed') return; L.stagePref = 'open'; changed(); },
    sync() { apply(); for (const fn of subs) { try { fn(api); } catch (e) { console.warn('[layout]', e); } } ui.wires(); },
    onChange(fn) { subs.add(fn); return () => subs.delete(fn); },
    reset() { Object.assign(L, DEF, { stagePref: null, topoPref: null, wide: false }); changed(); },
  };
  apply();
  return api;
}

/* ---------------------------------------------------------------- the one title bar */
function buildTitlebar(ui) {
  const sessBtn = h('button.tb-session', icon('folder', 16), h('span.tb-title'), h('span.tb-caret', '▾'));
  // auto relay: a picture, the words, and a real on/off switch (on = the knob sits right on purple)
  const relaySw = h('input.ngo-switch', { type: 'checkbox' });
  const relayBtn = h('label.tb-btn.tb-relay', icon('refresh', 16), h('span.tb-l', '自动'), relaySw);
  const openN = h('i.tb-open.tb-open-n', { hidden: true });
  const pinsN = h('span.tb-count', { hidden: true });
  const ledgerBtn = h('button.tb-btn.tb-ledger', icon('bookmark', 16), h('span.tb-l', '共识'), pinsN, openN);
  const apprLabel = h('span.tb-l', '总览');
  const apprN = h('span.tb-count.has-prop', { hidden: true });
  const blkN = h('span.tb-count.blocked', { hidden: true });
  const apprBtn = h('button.tb-btn.tb-approvals', { hidden: true }, icon('bell', 16), apprLabel, apprN, blkN);
  const stopAll = h('button.tb-btn.tb-stop-all', { hidden: true }, h('i.sq'), h('span.tb-l', '全部停止'));
  const topoBtn = h('button.tb-btn.topo-toggle-btn', { hidden: true }, h('span.tb-l', '协作'));
  const apiBtn = h('button.tb-btn.api-keys-btn', icon('lock', 16), h('span.tb-l', 'API'));
  const browserDot = h('i.br-dot', { hidden: true });
  const browserBtn = h('button.tb-btn.browser-toggle-btn', { hidden: true }, browserDot, h('span.tb-l', '浏览器'));
  const stageCount = h('span.tb-count', { hidden: true });
  const stageBtn = h('button.tb-btn.stage-toggle-btn', { hidden: true }, h('span.tb-l', '预览'), stageCount);
  const right = h('div.tb-right', relayBtn, apprBtn, ledgerBtn, stopAll, topoBtn, apiBtn, browserBtn, stageBtn);
  const el = h('header#titlebar', sessBtn, h('div.tb-drag'), right);
  sessBtn.onclick = () => toggleWindow('sessions', () => ui.openWindow('sessions', sessBtn));
  ledgerBtn.onclick = () => toggleWindow('pins', () => ui.openWindow('pins', ledgerBtn));
  apprBtn.onclick = () => toggleWindow('approvals', () => ui.openWindow('approvals', apprBtn));
  apiBtn.onclick = () => toggleWindow('providers', () => ui.openWindow('providers', apiBtn));
  tip(apiBtn, () => h('div.tip-text', '配置 Gemini / Claude / OpenAI 及自定义 API 密钥'));
  const paintWindows = () => {
    for (const [btn, id] of [[sessBtn, 'sessions'], [ledgerBtn, 'pins'], [apprBtn, 'approvals'], [apiBtn, 'providers']]) {
      const active = !!findWin(id);
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-pressed', String(active));
    }
  };
  onWinChange(paintWindows);
  paintWindows();
  tip(sessBtn, () => { const s = ui.store?.session; return s ? kv([['会话', s.title || s.id], ['id', s.id], ['工作区', s.cwd], ['状态', s.status === 'archived' ? '已归档' : '进行中']], '会话') : h('div.tip-text', '会话'); });
  tip(ledgerBtn, () => {
    const { pins = [], worklog = [] } = ui.store?.state || {};
    // one line per state word of the `words` policy (words.js), consensus first, then decisions
    const lines = (kind, rows, prefix) => stateGroups(ui.store, kind)
      .map(([word, states]) => [prefix + word, rows.filter((row) => states.includes(row.state)).length])
      .filter(([, n]) => n);
    return kv([...lines('pin', pins, '共识 · '), ...lines('worklog', worklog, '决策 · ')], '共识');
  });
  tip(stopAll, () => h('div.tip-text', '停止本会话里所有正在运行的回合'));
  tip(apprBtn, () => {
    const s = ui.store;
    const pending = (s?.approvals || []).filter((a) => !a.status || a.status === 'pending').length;
    const blocked = s?.blockedCount?.() ?? 0;
    const activeProj = (s?.projects || []).filter((p) => p.status === 'active').length;
    return kv([['待审批', pending], ['受阻项', blocked], ['长任务项目', activeProj]], '调度与运行总览');
  });
  stopAll.onclick = async () => {
    const store = ui.store;
    if (!store?.api?.stopAll) return;
    stopAll.disabled = true;
    try { const r = await store.api.stopAll(false); toast(`已停止 ${(r?.stopped || []).length} 个回合`, 'ok', 2600); await store.refreshState?.(); }
    catch (e) { toast(`全部停止失败：${e.message}`, 'bad'); }
    stopAll.disabled = false;
  };
  topoBtn.onclick = () => ui.layout?.toggleTopo();
  browserBtn.onclick = () => {
    if (!ui.layout.collapsed && ui.stage?.mode === 'browser') ui.layout.setCollapsed(true);
    else ui.openBrowser();
  };
  tip(browserBtn, () => h('div.tip-text', '打开右侧内嵌浏览器（登录、切换标签页与实时观看）'));
  stageBtn.onclick = () => ui.layout?.toggle();
  relaySw.onchange = async () => {
    const store = ui.store;
    const auto = store?.topology?.auto || store?.session?.auto;
    if (!auto || store.archived) { relaySw.checked = !!auto?.relay; return; }
    try { await store.api.patchSession({ auto: { ...auto, relay: relaySw.checked } }); await store.refreshState(); } catch (e) { toast(e.message, 'bad'); relaySw.checked = !!auto.relay; }
  };
  tip(relayBtn, () => { const a = ui.store?.topology?.auto || ui.store?.session?.auto; return a ? kv([['状态', a.relay ? '开：Agent 之间的回复自动接力' : '停：回复停在连线上等你放行'], ['最多跳数', a.max_hops ?? '—']], '自动') : null; });
  const BUSY_SET = new Set(['queued', 'starting', 'running', 'settling', 'waiting_workspace']);
  const busy = (store) => (store?.state?.turns || []).some((t) => BUSY_SET.has(t.status)) || [...(store?.live?.values?.() || [])].some((L) => BUSY_SET.has(L.status));
  function paintStop(store) { stopAll.hidden = !store?.state || !!store.archived || !busy(store); }
  function paint(store) {
    const s = store?.session;
    document.title = `${s ? s.title || s.id : 'AmeHarness'} · AmeHarness`;
    sessBtn.querySelector('.tb-title').textContent = s ? s.title || s.id : '未打开会话';
    sessBtn.classList.toggle('archived', !!store?.archived);
    const auto = store?.topology?.auto || s?.auto;
    relayBtn.hidden = !auto;
    relaySw.checked = !!auto?.relay;
    relaySw.disabled = !!store?.archived;
    relayBtn.classList.toggle('off', !!auto && !auto.relay);
    const pendingAppr = (store?.approvals || []).filter((a) => !a.status || a.status === 'pending').length;
    const blocked = store?.blockedCount?.() ?? 0;
    apprBtn.hidden = !store?.state;
    if (pendingAppr > 0 && blocked > 0) {
      apprLabel.textContent = '待批';
      apprN.hidden = false; apprN.textContent = String(pendingAppr);
      blkN.hidden = false; blkN.textContent = `阻 ${blocked}`;
    } else if (pendingAppr > 0) {
      apprLabel.textContent = '待批';
      apprN.hidden = false; apprN.textContent = String(pendingAppr);
      blkN.hidden = true;
    } else if (blocked > 0) {
      apprLabel.textContent = '受阻';
      apprN.hidden = true;
      blkN.hidden = false; blkN.textContent = String(blocked);
    } else {
      apprLabel.textContent = '总览';
      apprN.hidden = true;
      blkN.hidden = true;
    }
    const pins = store?.state?.pins || [];
    const n = pins.filter((p) => p.state === 'active').length;
    ledgerBtn.hidden = !store?.state;
    pinsN.hidden = !n;
    pinsN.textContent = String(n);
    pinsN.classList.toggle('has-prop', false);
    openN.hidden = true;
    ledgerBtn.classList.toggle('has-open', false);
    paintStop(store);
    const lay = ui.layout;
    const browserActive = !!lay && !lay.collapsed && ui.stage?.mode === 'browser';
    browserBtn.hidden = !lay;
    browserBtn.classList.toggle('active', browserActive);
    browserBtn.setAttribute('aria-pressed', String(browserActive));
    const browser = store?.browser;
    const browserRunning = (browser?.instances || []).some((i) => i.status === 'running');
    const browserWarn = browserRunning && (browser.takeover_active || (browser.bindings || []).some((b) =>
      b.takeover_active || b.needs_reconciliation || b.auth_or_captcha_needed ||
      ['needs_reconciliation', 'auth_or_captcha_needed'].includes(b.submission_state)));
    browserDot.hidden = !browserRunning;
    browserDot.classList.toggle('ok', browserRunning && !browserWarn);
    browserDot.classList.toggle('warn', !!browserWarn);
    topoBtn.hidden = !store?.state || !lay || lay.hasWorkers;
    if (lay && !topoBtn.hidden) {
      topoBtn.classList.toggle('active', !lay.topoHidden);
      topoBtn.setAttribute('aria-pressed', String(!lay.topoHidden));
    }
    stageBtn.hidden = !store?.state || !lay;
    if (lay) {
      const arts = (store?.targets || []).length || (store?.topology?.artifacts || []).length;
      stageBtn.classList.toggle('collapsed', lay.collapsed);
      stageBtn.classList.toggle('active', !lay.collapsed);
      stageBtn.setAttribute('aria-pressed', String(!lay.collapsed));
      stageCount.hidden = !(lay.collapsed && arts);
      if (lay.collapsed && arts) stageCount.textContent = String(arts);
    }
  }
  return { el, paint, paintStop };
}

boot().catch((e) => { console.warn(e); window.__HB_READY = { ok: false, error: String(e && e.message || e) }; });
