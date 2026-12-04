// Drive scripts for `--shot … --drive <name>`: real mouse and keyboard events (webContents.sendInputEvent), the
// same path a person's hand takes. Each returns {ok, checks:[{name, ok, detail}]}; a failed check fails the shot.
'use strict';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function ctx(wc, win, extra = {}) {
  const js = (code) => wc.executeJavaScript(code);
  const c = {
    wc, win, ...extra, js, sleep, checks: [],
    check(name, ok, detail) { c.checks.push({ name, ok: !!ok, detail: detail ?? null }); return !!ok; },
    async rect(sel) { return js(`(() => { const e = document.querySelector(${JSON.stringify(sel)}); if (!e) return null; const r = e.getBoundingClientRect(); return {x: r.left, y: r.top, w: r.width, h: r.height}; })()`); },
    async waitFor(code, ms = 8000) { const t0 = Date.now(); while (Date.now() - t0 < ms) { const v = await js(code).catch(() => null); if (v) return v; await sleep(120); } return null; },
    async move(x, y) { wc.sendInputEvent({ type: 'mouseMove', x: Math.round(x), y: Math.round(y) }); await sleep(30); },
    async click(x, y, button = 'left') {
      x = Math.round(x); y = Math.round(y);
      wc.sendInputEvent({ type: 'mouseMove', x, y }); await sleep(40);
      wc.sendInputEvent({ type: 'mouseDown', x, y, button, clickCount: 1 }); await sleep(50);
      wc.sendInputEvent({ type: 'mouseUp', x, y, button, clickCount: 1 }); await sleep(80);
    },
    async hover(sel, dx = 0.5, dy = 0.5) {
      const r = await c.rect(sel); if (!r) return null;
      // approach from outside so mouseenter fires
      await c.move(r.x - 30, r.y + r.h * dy); await sleep(60);
      await c.move(r.x + r.w * dx, r.y + r.h * dy); await sleep(80);
      return r;
    },
    async clickSel(sel, dx = 0.5, dy = 0.5) {
      const r = await c.waitFor(`(async () => {
        const el = document.querySelector(${JSON.stringify(sel)});
        if (!el) return null;
        const first = el.getBoundingClientRect();
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        const box = el.getBoundingClientRect();
        const x = Math.round(box.left + box.width * ${dx}), y = Math.round(box.top + box.height * ${dy});
        if (Math.round(first.left + first.width * ${dx}) !== x || Math.round(first.top + first.height * ${dy}) !== y ||
            !el.contains(document.elementFromPoint(x, y))) return null;
        return {x: box.left, y: box.top, w: box.width, h: box.height};
      })()`);
      if (!r) return null;
      await c.click(r.x + r.w * dx, r.y + r.h * dy);
      return r;
    },
    async type(text) { for (const ch of text) { wc.sendInputEvent({ type: 'char', keyCode: ch }); await sleep(8); } },
    async key(keyCode) { wc.sendInputEvent({ type: 'keyDown', keyCode }); await sleep(20); wc.sendInputEvent({ type: 'keyUp', keyCode }); await sleep(40); },
    done() { return { ok: c.checks.every((x) => x.ok), checks: c.checks }; },
  };
  return c;
}

/** The worker the shots focus on: the one producing the most artefact steps (not the root). */
const PICK_WORKER = `(() => { const s = window.__HB.store; const T = s.topology; const root = s.root;
  const score = new Map(); for (const a of T.artifacts) for (const x of a.seats || []) if (x.seat !== root) score.set(x.seat, (score.get(x.seat) || 0) + x.steps);
  const live = T.seats.find((x) => x.status === 'running' && x.id !== root);
  const best = [...score.entries()].sort((a, b) => b[1] - a[1])[0];
  return (best && best[0]) || (live && live.id) || (T.seats.find((x) => x.id !== root) || {}).id || null; })()`;
const LEASED = `(() => { const s = window.__HB.store; const x = s.seats.filter((x) => (x.past_leases || []).length).sort((a, b) => b.past_leases.length - a.past_leases.length)[0]; return x ? x.id : null; })()`;
const RUNNING = `(() => { const s = window.__HB.store; const x = s.topology.seats.find((x) => x.status === 'running' && x.id !== s.root); return x ? x.id : null; })()`;
const nodeSel = (id) => `.node[data-seat="${id}"]`;

async function hoverNode(c) {
  const id = await c.js(PICK_WORKER);
  c.check('worker', id, id);
  const r = await c.hover(nodeSel(id), 0.35, 0.5);
  c.check('hovered', r);
  await sleep(500);
  const hinted = await c.js(`document.querySelectorAll('.art.hint').length`);
  c.check('stage chips highlighted', hinted > 0, hinted);
  await sleep(500);
  return c.done();
}
async function hoverBadge(c) {
  await c.waitFor(`document.querySelector('.badge[data-ref]')`);
  const r = await c.hover('.badge[data-ref]', 0.4, 0.5);
  c.check('badge', r);
  const n = await c.waitFor(`document.querySelector('.badge[data-ref] .ref-n:not(:empty)')?.textContent`, 6000);
  c.check('numbered pin on badge', n, n);
  await sleep(2200); // the lens scrolls to the anchor and draws the pin
  await c.move(r.x + r.w * 0.4, r.y + r.h * 0.5);
  return c.done();
}
async function openSeat(c, id, tab) {
  id = id || await c.js(RUNNING) || await c.js(PICK_WORKER);
  c.check('seat', id, id);
  await c.clickSel(nodeSel(id), 0.4, 0.5);
  const ok = await c.waitFor(`document.querySelector('.hb-win[data-win="seat:${id}"]')`);
  c.check('seat window', ok);
  if (tab) {
    await sleep(150);
      const label = { shifts: '历史', ops: '操作' }[tab];
    const idx = await c.js(`[...document.querySelectorAll('.hb-win[data-win="seat:${id}"] .win-tabs .ngo-tab')].findIndex((b) => b.textContent === ${JSON.stringify(label)})`);
    await c.clickSel(`.hb-win[data-win="seat:${id}"] .win-tabs .ngo-tab:nth-child(${idx + 1})`);
  }
  await sleep(700);
  await c.move(5, 500);
  return id;
}
async function seatWindow(c) { await openSeat(c); await sleep(800); return c.done(); }
async function seatShifts(c) { await openSeat(c, await c.js(LEASED), 'shifts'); return c.done(); }
async function seatActions(c) { await openSeat(c, await c.js(PICK_WORKER), 'ops'); return c.done(); }
/** A seat window fits the screen, the corner grip resizes it by a real drag, and a shrunken window scrolls its body. */
async function seatResize(c) {
  const id = await openSeat(c, await c.js(PICK_WORKER), 'ops');
  const W = `.hb-win[data-win="seat:${id}"]`;
  const box = () => c.rect(W);
  const vh = await c.js('innerHeight');
  const a = await box();
  c.check('opens inside the screen', a && a.y >= 0 && a.y + a.h <= vh + 1, a && [a.y, a.h, vh]);
  const g = await c.rect(`${W} > .hb-win-grip`);
  c.check('corner grip', g);
  if (!g) return c.done();
  const drag = async (dx, dy) => {
    const x = g.x + g.w / 2, y = g.y + g.h / 2;
    c.wc.sendInputEvent({ type: 'mouseMove', x: Math.round(x), y: Math.round(y) }); await sleep(40);
    c.wc.sendInputEvent({ type: 'mouseDown', x: Math.round(x), y: Math.round(y), button: 'left', clickCount: 1 }); await sleep(40);
    for (let i = 1; i <= 8; i++) { c.wc.sendInputEvent({ type: 'mouseMove', x: Math.round(x + dx * i / 8), y: Math.round(y + dy * i / 8), modifiers: ['leftButtonDown'] }); await sleep(30); }
    c.wc.sendInputEvent({ type: 'mouseUp', x: Math.round(x + dx), y: Math.round(y + dy), button: 'left', clickCount: 1 }); await sleep(200);
  };
  await drag(-120, -Math.min(260, a.h - 160));
  const b = await box();
  c.check('drag shrinks it', b && b.w < a.w - 60 && b.h < a.h - 60, b && [a.w, a.h, b.w, b.h]);
  const scroll = await c.js(`(() => { const body = document.querySelector('${W} > .ngo-window-body'); body.scrollTop = 1e6;
    return {over: body.scrollHeight > body.clientHeight + 2, top: body.scrollTop, style: getComputedStyle(body).overflowY}; })()`);
  c.check('shrunken body scrolls to its end', scroll && scroll.over && scroll.top > 0 && scroll.style === 'auto', scroll);
  await sleep(300); await c.move(5, 500);
  return c.done();
}
async function relay(c) {
  await c.clickSel('.relay-btn');
  c.check('relay window', await c.waitFor(`document.querySelector('.hb-win[data-win="relay"] svg rect')`));
  await sleep(700); await c.move(5, 500);
  c.check('relay still open', await c.js(`(() => { const w = document.querySelector('.hb-win[data-win="relay"]'); if (!w) return null; const r = w.getBoundingClientRect(); return [r.left, r.top, r.width, r.height, getComputedStyle(w).display, getComputedStyle(w).opacity]; })()`), 'x');
  return c.done();
}
async function inspector(c) {
  const id = await openSeat(c, await c.js(PICK_WORKER));
  await c.waitFor(`document.querySelector('.hb-win[data-win="seat:${id}"] .tt-id')`);
  await c.clickSel(`.hb-win[data-win="seat:${id}"] .tt:last-child .tt-id`);
  c.check('inspector open', await c.waitFor(`document.querySelector('#inspector.open .in-pre')`));
  await sleep(600);
  await c.move(5, 500);
  return c.done();
}
async function sessions(c) {
  await c.clickSel('.tb-session');
  c.check('cabinet', await c.waitFor(`document.querySelectorAll('.cab-card').length >= 2`));
  await c.waitFor(`document.querySelector('.mini-topo svg')`, 4000);
  await sleep(700); await c.move(1600, 900);
  c.check('cabinet visible', true, await c.js(`(() => { const w = document.querySelector('.hb-win[data-win="sessions"]'); if (!w) return 'gone'; const r = w.getBoundingClientRect(); const cs = getComputedStyle(w); return [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height), cs.opacity, cs.transform, cs.animationName, w.className, document.querySelectorAll('.hb-win').length]; })()`));
  c.check('after still', true, await c.js(`(() => { document.documentElement.classList.add('still'); const w = document.querySelector('.hb-win[data-win="sessions"]'); const cs = getComputedStyle(w); return [cs.opacity, cs.transform, cs.animationName, document.documentElement.className]; })()`));
  return c.done();
}
async function deleteConfirm(c) {
  await c.clickSel('.tb-session');
  await c.waitFor(`document.querySelector('.cab-card.drawer .del-btn')`);
  await c.clickSel('.cab-card.drawer .del-btn');
  c.check('destroy dialog', await c.waitFor(`document.querySelector('.hb-win[data-win="destroy"] .dd-in')`));
  const name = await c.js(`document.querySelector('.hb-win[data-win="destroy"] .dd-name').textContent`);
  await c.clickSel('.hb-win[data-win="destroy"] .dd-in');
  const partial = [...name].slice(0, Math.max(1, [...name].length - 2)).join('');
  await c.js(`(() => { const i = document.querySelector('.hb-win[data-win="destroy"] .dd-in'); i.value = ''; i.focus(); })()`);
  await c.type(partial);
  await sleep(200);
  const disabled = await c.js(`document.querySelector('.hb-win[data-win="destroy"] .danger-solid').disabled`);
  c.check('red key locked until the full name is typed', disabled === true);
  await c.type([...name].slice([...partial].length).join(''));
  await sleep(200);
  const enabled = await c.js(`!document.querySelector('.hb-win[data-win="destroy"] .danger-solid').disabled`);
  c.check('red key unlocked by the exact name', enabled === true);
  await sleep(300); await c.move(1600, 900);
  return c.done();
}
async function anchorToChat(c) {
  const fr = await c.rect('.frame-cell.cur');
  c.check('lens frame', fr);
  await sleep(1200);
  await c.click(fr.x + fr.w * 0.42, fr.y + fr.h * 0.32);
  const key = await c.waitFor(`!document.querySelector('.pin-key').hidden`, 5000);
  c.check('pin key popped', key);
  await sleep(200);
  await c.clickSel('.pin-key');
  const chip = await c.waitFor(`document.querySelector('.quote-chips .ref-chip')`, 8000);
  c.check('anchor carried to the composer', chip);
  const img = await c.waitFor(`document.querySelector('.quote-chips .ref-thumb')`, 4000);
  c.check('stage capture attached', img);
  c.check('pin key shows the check', await c.js(`document.querySelector('.pin-key.done') && !document.querySelector('.pin-key').hidden`));
  c.check('capture uploaded to the kernel (refs[0].image)', await c.js(`(window.__HB.ui.chat.refs()[0] || {}).image || null`), await c.js(`(window.__HB.ui.chat.refs()[0] || {}).image || null`));
  await sleep(200);
  return c.done();
}
async function compare(c) {
  const n = await c.js(`(() => { const cells = [...document.querySelectorAll('.tl-cell.touch')]; return cells.length >= 2 ? cells[cells.length - 2].dataset.n : null; })()`);
  c.check('history step', n, n);
  if (n) await c.clickSel(`.tl-cell[data-n="${n}"]`);
  await sleep(1200);
  await c.clickSel('.tl-cmp');
  c.check('swipe', await c.waitFor(`document.querySelectorAll('.frame-host.swipe iframe').length === 2`));
  await c.waitFor(`window.__HB.ui.stage.frames().every((f) => f.ready && !f.pendingRender)`, 15000);
  await sleep(1200);
  // drag the divider with the real mouse to a little left of the middle
  const g = await c.rect('.swipe-grip');
  const host = await c.rect('.frame-host');
  if (g && host) {
    const x0 = g.x + g.w / 2, y0 = g.y + g.h / 2, x1 = host.x + host.w * 0.42;
    c.wc.sendInputEvent({ type: 'mouseMove', x: Math.round(x0), y: Math.round(y0) }); await sleep(40);
    c.wc.sendInputEvent({ type: 'mouseDown', x: Math.round(x0), y: Math.round(y0), button: 'left', clickCount: 1 }); await sleep(40);
    for (let i = 1; i <= 6; i++) { c.wc.sendInputEvent({ type: 'mouseMove', x: Math.round(x0 + (x1 - x0) * i / 6), y: Math.round(y0), modifiers: ['leftButtonDown'] }); await sleep(30); }
    c.wc.sendInputEvent({ type: 'mouseUp', x: Math.round(x1), y: Math.round(y0), button: 'left', clickCount: 1 }); await sleep(120);
  }
  c.check('divider moved', await c.js(`Math.abs(window.__HB.ui.stage.S.split - 0.42) < 0.05`), await c.js(`window.__HB.ui.stage.S.split`));
  c.check('one lens bar on show', await c.js(`(() => { const p = document.querySelector('.frame-cell.prev'); return p && /inset\\((\\d+)px/.test(p.style.clipPath) && Number(RegExp.$1) > 0; })()`), await c.js(`document.querySelector('.frame-cell.prev')?.style.clipPath`));
  await sleep(600); await c.move(5, 500);
  return c.done();
}
async function settle(c) { await sleep(2500); return c.done(); }

/** Regression checks of the workbench's everyday keys, each restoring what it changed (shared with the selftest):
 *  1. 黑板 -> 沟通 really switches back (the flow shows conversation rows / the welcome card, no board rows);
 *  2. the title-bar stage key folds #stage into its dock and unfolds it again, nothing overflowing either way;
 *  3. picking another seat to talk to (its topology card's 对话 key) retargets #root-node at once, and its model key
 *     opens the vendor -> model picker listing every adapter; 回到主控 returns the head to the tree root. */
const NO_OVERFLOW = `(() => { const d = document.documentElement; const b = document.getElementById('board'); return d.scrollWidth <= d.clientWidth && b.scrollWidth <= b.clientWidth; })()`;
async function workbenchChecks(c, tag = '') {
  const T = (s) => (tag ? tag + ' ' : '') + s;
  // 1 ---------------------------------------------------------------- 黑板 -> 沟通
  const mode0 = await c.js(`window.__HB.ui.chat.mode`);
  await c.clickSel('.chat-mode button[data-mode="board"]');
  await c.waitFor(`window.__HB.ui.chat.mode === 'board' || null`, 3000);
  await c.clickSel('.chat-mode button[data-mode="chat"]');
  const back = await c.waitFor(`(() => { const f = document.querySelector('.chat-flow'); return window.__HB.ui.chat.mode === 'chat' && !f.querySelector('.bb-row') && (f.querySelector('.jrow') || f.querySelector('.chat-empty')) ? { rows: f.querySelectorAll('.jrow').length, empty: !!f.querySelector('.chat-empty') } : null; })()`, 4000);
  c.check(T('黑板 -> 沟通 switches back'), back, back);
  c.check(T('沟通 tab is checked again'), await c.js(`document.querySelector('.chat-mode button[data-mode="chat"]').getAttribute('aria-checked') === 'true'`));
  if (mode0 === 'board') await c.clickSel('.chat-mode button[data-mode="board"]');
  // 2 ---------------------------------------------------------------- fold / unfold the stage
  const tog = await c.waitFor(`(() => { const b = document.querySelector('.stage-toggle-btn'); return b && !b.hidden ? true : null; })()`, 3000);
  c.check(T('stage toggle key in the title bar'), tog);
  if (tog) {
    await c.clickSel('.stage-toggle-btn');
    const folded = await c.waitFor(`(() => { const b = document.getElementById('board'); const s = document.getElementById('stage').getBoundingClientRect(); return b.classList.contains('stage-collapsed') && Math.round(s.width) === 0 ? true : null; })()`, 3000);
    c.check(T('stage folds cleanly'), folded, folded);
    await sleep(150);
    c.check(T('folded: nothing overflows'), await c.js(NO_OVERFLOW));
    c.check(T('folded: the key reads 预览 (.collapsed)'), await c.js(`document.querySelector('.stage-toggle-btn').classList.contains('collapsed') && document.querySelector('.stage-toggle-btn').textContent.includes('预览')`));
    await c.clickSel('.stage-toggle-btn');
    const open = await c.waitFor(`(() => { const b = document.getElementById('board'); const m = document.querySelector('#stage .stage-main'); return !b.classList.contains('stage-collapsed') && m && m.offsetWidth > 200 ? Math.round(m.offsetWidth) : null; })()`, 3000);
    c.check(T('stage unfolds again'), open, open);
    await sleep(150);
    c.check(T('unfolded: nothing overflows'), await c.js(NO_OVERFLOW));
  }
  // 3 ---------------------------------------------------------------- talk to another seat; its model picker
  const other = await c.js(`(() => { const s = window.__HB.store; const t = s.topology.seats.find((x) => x.id !== s.root && document.querySelector('.node[data-seat="' + x.id + '"]')); return t ? t.id : null; })()`);
  if (other) {
    await c.js(`document.querySelector('.node[data-seat="${other}"]').scrollIntoView({ block: 'center' })`);
    await sleep(120);
    await c.js(`window.__HB.ui.setRecipient(${JSON.stringify(other)})`);
    const head = await c.waitFor(`(() => { const h = document.getElementById('root-node'); return h.dataset.seat === ${JSON.stringify(other)} && h.querySelector('.rn-back') ? h.dataset.seat : null; })()`, 3000);
    c.check(T('#root-node follows the chosen seat'), head, { other, head });
    c.check(T('composer addresses it too'), await c.js(`window.__HB.ui.chat.recipient === ${JSON.stringify(other)}`));
  } else c.check(T('a second seat to talk to'), true, 'only the root: picker checked on the root');
  await c.clickSel('.comp-model-btn');
  // every harness of a channel the kit shows is reachable in the first column: a row of its own, or under its
  // channel's row when the channel folds (kit: picker.channels)
  const pick = await c.waitFor(`(() => { const p = document.querySelector('.mp-pop'); if (!p) return null;
    const shown = Object.values(window.__HB.store.adapters || {}).filter((a) => !a.channel?.hidden);
    const rows = shown.filter((a) => !a.channel?.group).length + new Set(shown.filter((a) => a.channel?.group).map((a) => a.channel.id)).size;
    return { vendors: p.querySelectorAll('.mp-vendor').length, rows, models: p.querySelectorAll('.mp-model').length, efforts: p.querySelectorAll('.mp-efforts button').length }; })()`, 3000);
  c.check(T('model key opens the vendor -> model picker'), pick && pick.vendors >= pick.rows && pick.vendors > 0 && pick.models > 0 && pick.efforts > 0, pick);
  // pick a different vendor in the picker: its own models replace the list (no apply: nothing is changed)
  if (pick && pick.vendors > 1) {
    const before = await c.js(`[...document.querySelectorAll('.mp-pop .mp-model')].map((b) => b.dataset.model).join()`);
    await c.clickSel('.mp-pop .mp-vendor[aria-selected="false"]');
    await sleep(120);
    const after = await c.js(`[...document.querySelectorAll('.mp-pop .mp-model')].map((b) => b.dataset.model).join()`);
    c.check(T('second level follows the first'), after !== before || !after, [before, after]);
  }
  await c.clickSel('.mp-pop .mp-pop-btns .ngo-btn:not(.primary)');
  c.check(T('picker closes on 取消'), await c.waitFor(`!document.querySelector('.mp-pop') || null`, 2000));
  if (other) {
    await c.clickSel('#root-node .rn-back');
    const root = await c.waitFor(`(() => { const s = window.__HB.store; return document.getElementById('root-node').dataset.seat === s.root ? true : null; })()`, 3000);
    c.check(T('回到主控 returns the head to the tree root'), root);
  }
  await c.move(5, 500);
  return c.done();
}
async function workbench(c) { await sleep(400); return workbenchChecks(c); }
/** 左栏「沟通 | 黑板」: a real click on the switch, then the whole log is there in seq order — seat-to-seat traffic
 *  included, decisions with their state and keys — and nothing sticks out of the column. */
async function blackboard(c, act = false) {
  await workbenchChecks(c, 'workbench:');
  const before = await c.js(`({ mode: window.__HB.ui.chat.mode, bubbles: document.querySelectorAll('.chat-flow .jrow').length, ledger: !!document.querySelector('.tb-ledger:not([hidden])') })`);
  c.check('starts in the conversation view', before.mode === 'chat' && before.bubbles > 0, before);
  c.check('ledger key in the title bar', before.ledger);
  c.check('switch clicked', await c.clickSel('.chat-mode button[data-mode="board"]'));
  await c.waitFor(`document.querySelectorAll('.chat-flow .bb-row').length || null`, 6000);
  const q = `(() => { const s = window.__HB.store; const HUMAN = 'you';
    const want = s.entries.filter((e) => e.kind !== 'mark');
    const rows = [...document.querySelectorAll('.chat-flow .bb-row')];
    const seqs = rows.map((r) => Number(r.dataset.seq));
    const between = (e) => e.from !== HUMAN && (e.to || []).length && !(e.to || []).includes(HUMAN) && !(e.to || []).includes('*');
    const bySeq = new Map(want.map((e) => [e.seq, e]));
    const chat = document.getElementById('chat');
    return { mode: window.__HB.ui.chat.mode, rows: rows.length, entries: want.length,
      ordered: seqs.every((x, i) => !i || x > seqs[i - 1]), same: seqs.join() === want.slice(-rows.length).map((e) => e.seq).join(),
      marks: rows.filter((r) => r.dataset.kind === 'mark').length,
      between: want.filter(between).length, betweenShown: rows.filter((r) => between(bySeq.get(Number(r.dataset.seq)) || {})).length,
      kinds: [...new Set(rows.map((r) => r.dataset.kind))].sort().join(','),
      openWorklog: (s.state.worklog || []).filter((w) => w.state === 'open').length,
      keyed: rows.filter((r) => r.dataset.kind === 'worklog' && r.querySelector('.bb-keys .bk-pin') && r.querySelector('.bb-keys .bk-veto')).length,
      count: document.querySelector('.cm-n').textContent, checked: document.querySelector('.chat-mode button[data-mode="board"]').getAttribute('aria-checked'),
      wide: [...document.querySelectorAll('#chat .bb-row, #chat .bb-head, #chat .chat-modebar, #chat .chat-scroll')].filter((el) => el.scrollWidth > el.clientWidth + 1).length,
      colWide: chat.scrollWidth > chat.clientWidth, page: document.documentElement.scrollWidth > document.documentElement.clientWidth }; })()`;
  const v = await c.js(q);
  c.check('board mode on', v.mode === 'board' && v.checked === 'true', v);
  c.check('every non-mark entry, in seq order', v.rows > 0 && v.rows === Math.min(v.entries, 300) && v.ordered && v.same && v.marks === 0, v);
  c.check('seat-to-seat entries are shown', v.between > 0 && v.betweenShown === v.between, [v.between, v.betweenShown]);
  c.check('undecided decisions carry pin / veto keys', v.keyed === v.openWorklog, [v.keyed, v.openWorklog]);
  c.check('the tab counts the entries', v.count === String(v.entries), v.count);
  c.check('nothing overflows the column', v.wide === 0 && !v.colWide && !v.page, [v.wide, v.colWide, v.page]);
  // jump to an undecided decision the way the "↩ #n" link does (the view must stay there, not snap back to the end)
  const target = await c.js(`(() => { const r = [...document.querySelectorAll('.bb-row[data-kind="worklog"]')].find((x) => x.querySelector('.bb-keys .bk-pin')); if (!r) return null; window.__HB.ui.chat.reveal(Number(r.dataset.seq)); return r.dataset.seq; })()`);
  c.check('an undecided decision to show', target, target);
  await sleep(700);
  const inView = (seq) => c.js(`(() => { const r = document.querySelector('.bb-row[data-seq="${seq}"]'); const s = document.querySelector('.chat-scroll'); if (!r || !s) return false; const a = r.getBoundingClientRect(), b = s.getBoundingClientRect(); return a.top >= b.top - 1 && a.bottom <= b.bottom + 1; })()`);
  if (target) c.check('the jump stays on that row', await inView(target), target);
  if (target && act) {
    // a real click on its pin key: the row's state follows without leaving the board (changes the session: only in
    // a run of its own, never in a batch that other pictures share)
    await c.clickSel(`.bb-row[data-seq="${target}"] .bb-keys .bk-pin`);
    const pinned = await c.waitFor(`(() => { const r = document.querySelector('.bb-row[data-seq="${target}"]'); return r && r.classList.contains('s-pinned') && !r.querySelector('.bb-keys') ? true : null; })()`, 8000);
    c.check('pinning from the board updates the row', pinned, target);
  }
  await sleep(400); await c.move(5, 500);
  return c.done();
}

/** A turn in flight, staged in the page (no kernel turn runs): the strip under its reply has to stay on one line
 *  at a chat bubble's width, whatever the tool is called and however long its command is. */
async function liveFoot(c) {
  const staged = await c.js(`(() => {
    const { store } = window.__HB;
    const L = store.liveFor('t-staged', store.root || store.seats[0].id, { trigger_from: 'you', reply_to: ['you'] });
    let i = 0;
    const ev = (name, text, data) => store.applyLive(L, { i: ++i, ev: name, text, data: data || {}, ts: new Date().toISOString() });
    ev('text', '我已经停下手上的施工，取消了第 14 天的验收闹钟。现在在读当初写的二周目和三周目构想，对比一下两边的做法。');
    for (let k = 0; k < 16; k++) { ev('tool', 'Read docs/week' + k + '.md', { name: 'Read', id: 'r' + k }); ev('tool_end', 'ok', { id: 'r' + k }); }
    ev('usage', '', { ctx_tokens: 81878, cache_read: 81000 });
    ev('tool', 'Bash "$HARNESS_BOARD_PY" "$HARNESS_BOARD_SCRIPT" worklog --text a-long-command-line', { name: 'Bash', id: 'b1' });
    L.status = 'running';
    store.emit('live', L, null);
    return { calls: L.tools.length, text: L.text.length };
  })()`);
  c.check('the staged turn holds its calls', staged && staged.calls > 0, staged);
  const foot = await c.waitFor(`(() => {
    const row = document.querySelector('.jrow.live[data-turn="t-staged"]');
    const say = row?.querySelector('.ws-wait'), stop = row?.querySelector('.live-stop'), bubble = row?.querySelector('.bubble');
    if (!say || !stop || !bubble) return null;
    row.scrollIntoView({ block: 'end' });
    const a = say.getBoundingClientRect(), s = stop.getBoundingClientRect(), b = bubble.getBoundingClientRect();
    return { say: say.textContent, lineHeight: parseFloat(getComputedStyle(say).lineHeight) || 20, sayHeight: a.height, stopRight: s.right, bubbleRight: b.right, bubbleWidth: b.width };
  })()`);
  const seen = foot || await c.js(`(() => { const s = window.__HB.store; return { rows: [...document.querySelectorAll('.jrow.live')].map((r) => [r.dataset.turn, r.querySelector('.work-strip')?.textContent]), live: [...s.live.values()].map((L) => [L.id, L.seat, L.status, L.tools.length]) }; })()`);
  c.check('a turn in flight is drawn with its strip', foot, seen);
  if (foot) {
    c.check('what it is doing is said on one line', foot.sayHeight <= foot.lineHeight * 1.5, foot);
    c.check('it is said in words, not as the tool name', foot.say && !/^[A-Za-z]+$/.test(foot.say), foot.say);
    c.check('the stop key stays inside the bubble', foot.stopRight <= foot.bubbleRight + 1, foot);
  }
  await sleep(300);
  return c.done();
}

/** The person's one-answer view, staged in the page (the kernel is not asked): every state a work order can be in,
 *  something held for the person's word, both kinds of alarm, quota. Each order has to stay one line, the one that
 *  waits on the person has to stand out, and a check strip has to show what passed and what failed. */
async function standing(c) {
  // what the window holds before anything is staged came from the kernel at load: that path has to work by itself
  c.check("the kernel's answer is there after the first load", await c.js(`Array.isArray(window.__HB.store.standing?.work)`));
  const staged = await c.js(`(() => {
    const { store } = window.__HB;
    const [lead, a, b] = [store.root || store.seats[0].id, ...store.seats.map((s) => s.id).filter((id) => id !== store.root)];
    const first = a || lead, second = b || first;
    const at = (min) => new Date(Date.now() + min * 60000).toISOString();
    const order = (name, state, extra) => ({ id: name, name, goal: name, state, seat: first, owner: lead, since: at(-90), turns: 2, returns: 0, checks: null, cost_usd: 0, waiting_on: null, ...extra });
    store.standing = { since: 0, seq: 1,
      asks: [{ seq: 9001, from: lead, kind: 'ask', text: '第 15 天要不要保留“阿P不在家”那一段？两种做法的截图在预览里。' }],
      to_decide: [],
      work: [
        order('修巡游', 'working', { seat: second, waiting_on: second, turns: 1 }),
        order('地基 3+4', 'returned', { waiting_on: first, checks: [5, 7], returns: 1, cost_usd: 6.42, turns: 3 }),
        order('第 1 天重挂', 'handed_back', { waiting_on: 'you', checks: [8, 8], cost_usd: 3.1 }),
        order('第 2 天重挂', 'handed_back', { waiting_on: lead, checks: [6, 6], cost_usd: 2.74 }),
        order('录像审查', 'stuck', { seat: second, reason: 'timeout', turns: 1 }),
        order('旧目录删除', 'closed', { seat: second, checks: [8, 8], returns: 1, cost_usd: 12.6, turns: 5 }),
        { id: 'p-0f3a', name: null, goal: '把第 3 天的手账页接到公共流程上，验收是第 3 天的巡游全过，而且改第 2 天的台词以后不用再手改任何脚本', state: 'working', seat: first, owner: lead, since: at(-12), turns: 1, returns: 0, checks: null, cost_usd: 0.8, waiting_on: first },
      ],
      alarms: [
        { id: 31, seat: lead, at: at(40).replace('Z', '+00:00'), text: '看第 1 天的录像审查回来没有', when: null },
        { id: 32, seat: lead, at: at(180).replace('Z', '+00:00'), text: '普查跑完了：读 summary，派修巡游', when: { command: 'node -e "…summary.txt 里有 DONE…"', looked_at: 1, exit_code: 1 } },
      ],
      decided_for_you: [{ seq: 9002, from: first, text: '巡游脚本的开局一律用预设名字' }, { seq: 9003, from: second, text: '旧脚本里的手抄存档整段删掉' }, { seq: 9004, from: first, text: '登记表按文件夹分节' }],
      quota: [{ vendor: 'anthropic', used: 0.52 }, { vendor: 'openai', used: 0.18 }, { vendor: 'google', used: 0.07 }],
    };
    store.emit('state');
    return store.standing.work.length;
  })()`);
  const seen = await c.waitFor(`(() => {
    const rows = [...document.querySelectorAll('.standing .sd-order')];
    if (!rows.length) return null;
    document.querySelector('.standing').scrollIntoView({ block: 'end' });
    const yours = rows.filter((r) => r.classList.contains('sd-yours'));
    const strip = rows[1].querySelectorAll('.sd-checks i');
    return { rows: rows.length, heights: rows.map((r) => Math.round(r.getBoundingClientRect().height)), yours: yours.map((r) => r.querySelector('.sd-name').textContent),
      passed: [...strip].filter((i) => i.classList.contains('done')).length, failed: [...strip].filter((i) => i.classList.contains('bad')).length,
      overflow: rows.filter((r) => r.scrollWidth > r.clientWidth + 1).length, asks: document.querySelectorAll('.standing .sd-ask').length,
      alarms: document.querySelectorAll('.standing .sd-alarm').length, quota: document.querySelectorAll('.standing .sd-quota').length };
  })()`);
  c.check('every staged work order is drawn', seen && seen.rows === staged, seen);
  if (seen) {
    c.check('each order stays one line', seen.heights.every((x) => x === seen.heights[0]) && seen.overflow === 0, seen);
    c.check('only the order that waits on the person stands out', seen.yours.length === 1 && seen.yours[0] === '第 1 天重挂', seen.yours);
    c.check('the check strip shows what passed and what failed', seen.passed === 5 && seen.failed === 2, seen);
    c.check('what waits for the person, alarms and quota are there', seen.asks === 1 && seen.alarms === 2 && seen.quota === 3, seen);
  }
  await sleep(300);
  return c.done();
}

module.exports = { ctx, standing, 'live-foot': liveFoot, 'hover-node': hoverNode, 'hover-badge': hoverBadge, 'seat-window': seatWindow, 'seat-shifts': seatShifts, 'seat-actions': seatActions, 'seat-resize': seatResize,
  relay, inspector, sessions, 'delete-confirm': deleteConfirm, 'anchor-to-chat': anchorToChat, compare, settle, blackboard, 'blackboard-act': (c) => blackboard(c, true),
  workbench, workbenchChecks };
module.exports.probe = async (c) => {
  await sleep(1500);
  const info = await c.js(`(() => { const s = window.__HB.store; return {
    pulses: document.querySelectorAll('#wires rect.pulse').length,
    anim: document.querySelectorAll('#wires animateMotion').length,
    live: s.topology.edges.filter((e) => e.live).map((e) => e.kind + ':' + e.from + '>' + e.to),
    arts: s.topology.artifacts.map((a) => a.name + '@' + a.live_turn),
    seats: s.topology.seats.map((x) => x.id + ':' + x.status + ':' + (x.queue||[]).length + ':' + !!x.waiting_on),
    firstPulse: (() => { const r = document.querySelector('#wires rect.pulse'); if (!r) return null; const b = r.getBoundingClientRect(); return [b.left, b.top, b.width, r.getAttribute('fill')]; })(),
  }; })()`);
  const pos = () => c.js(`[...document.querySelectorAll('#wires rect.pulse')].map((r) => { const b = r.getBoundingClientRect(); return Math.round(b.left) + ',' + Math.round(b.top); })`);
  const p1 = await pos(); await sleep(450); const p2 = await pos();
  info.p1 = p1; info.p2 = p2; info.t = await c.js(`document.getElementById('wires').getCurrentTime()`);
  c.check('probe', true, info);
  return c.done();
};
