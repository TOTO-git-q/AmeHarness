// Key interactions, end to end, with real mouse/keyboard events against a real kernel (scene `selftest`):
//   electron . -- --selftest [--size 1680x1000]
// 1. say -> the reply streams in a live bubble -> a decision badge pops before the turn ends -> pin it -> sticky
// 2. say again while busy -> envelope on the node -> after the turn the queue drains on its own
// 3. fork -> a side branch appears in the topology
// 4. drop a new lens folder into HUB/lenses -> the stage switches to it without a reload
// 5. archive -> the session moves to the archive drawer and the main view goes read-only -> take it out again
// 6. destroy needs the exact session name
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function typeInto(c, sel, text) {
  await c.clickSel(sel);
  await c.js(`(() => { const i = document.querySelector(${JSON.stringify(sel)}); i.focus(); i.value = ''; })()`);
  await c.type(text);
}

async function run(c) {
  const t0 = Date.now();
  const S = (code) => c.js(`(() => { const s = window.__HB.store; ${code} })()`);

  /* 0 ------------------------------------------------------------------ everyday keys before anything was said */
  const drives = require('./drives.js');
  const empty0 = await c.js(`document.querySelectorAll('.chat-flow .jrow').length`);
  await drives.workbenchChecks(c, empty0 ? '0 (with messages)' : '0 (empty chat)');
  if (!empty0) c.check('0 empty chat shows the welcome card', await c.js(`!!document.querySelector('.chat-flow .chat-empty .ce-head')`));

  /* 1 ------------------------------------------------------------------ live bubble, live badge, pin -> sticky */
  await typeInto(c, '.comp-input', 'selftest one');
  await c.key('Enter');
  c.check('1 live bubble streams', await c.waitFor(`document.querySelector('.chat-live .jrow.live .bubble')`, 10000));
  const badge = await c.waitFor(`(() => { const b = [...document.querySelectorAll('.badge')].find((x) => x.textContent.includes('自测')); if (!b) return null;
    const running = [...window.__HB.store.live.values()].some((L) => L.status === 'running'); return { seq: b.dataset.seq, running }; })()`, 12000);
  c.check('1 decision badge appears mid-turn', badge && badge.running, badge);

  /* 2 ------------------------------------------------------------------ busy -> envelope -> auto drain */
  await typeInto(c, '.comp-input', 'selftest two');
  await c.key('Enter');
  const env = await c.waitFor(`document.querySelector('.root-node .envs .env') ? true : null`, 6000);
  c.check('2 envelope on the busy node', env);
  if (badge) {
    await c.clickSel(`.badge[data-seq="${badge.seq}"] .bk-pin`);
    const st = await c.waitFor(`(() => { const p = (window.__HB.store.state.pins || []).find((x) => x.state === 'active' && x.text.includes('自测')); const cnt = Number.parseInt(document.querySelector('.tb-ledger .tb-count')?.textContent || '0', 10); return p && cnt >= 1 ? true : null; })()`, 8000);
    c.check('1 pinned decision becomes an active pin', st);
  }
  const drained = await c.waitFor(`(() => { const s = window.__HB.store; const ts = (s.state.turns || []).filter((t) => t.seat === s.root);
    return ts.length >= 2 && ts.some((t) => (t.drained || []).length || t.status === 'running' || t.status === 'done') && !document.querySelector('.root-node .envs .env') ? ts.length : null; })()`, 20000);
  c.check('2 queue drained into the next turn', drained, drained);
  await c.waitFor(`!(window.__HB.store.state.turns || []).some((t) => t.status === 'running' || t.status === 'queued') || null`, 20000);

  /* 3 ------------------------------------------------------------------ fork -> side branch */
  const worker = await S(`return s.topology.seats.find((x) => x.id !== s.root)?.id || null;`);
  if (worker) {
    await c.clickSel(`.node[data-seat="${worker}"]`, 0.4, 0.5);
    await c.waitFor(`document.querySelector('.hb-win[data-win="seat:${worker}"]')`);
    const idx = await c.js(`[...document.querySelectorAll('.hb-win[data-win="seat:${worker}"] .win-tabs .ngo-tab')].findIndex((b) => b.textContent === '操作')`);
    await c.clickSel(`.hb-win[data-win="seat:${worker}"] .win-tabs .ngo-tab:nth-child(${idx + 1})`);
    await sleep(200);
    const btn = await c.js(`(() => { const b = [...document.querySelectorAll('.hb-win[data-win="seat:${worker}"] .ops .ngo-btn')].find((x) => x.textContent.includes('分叉')); if (!b) return null; b.dataset.t = 'fork'; b.scrollIntoView({ block: 'center' }); return true; })()`);
    await sleep(150);
    if (btn) await c.clickSel(`.hb-win[data-win="seat:${worker}"] .ngo-btn[data-t="fork"]`);
    const fork = await c.waitFor(`document.querySelector('.node[data-via="fork"]') ? document.querySelector('.node[data-via="fork"]').dataset.seat : null`, 10000);
    c.check('3 fork shows as a side branch', fork, fork);
    await c.key('Escape');
  } else c.check('3 fork shows as a side branch', false, 'no worker seat');

  /* 4 ------------------------------------------------------------------ hot-load a lens dropped into HUB/lenses */
  const dir = path.join(c.hub, 'lenses', 'zz-selftest');
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, 'lens.json'), JSON.stringify({ id: 'zz-selftest', name: 'selftest lens', icon: '★', version: '0.0.1', entry: 'view.html', priority: 99, match: { ext: ['.html'], glob: [], url: [], mime: [] }, capabilities: [] }));
  fs.writeFileSync(path.join(dir, 'view.html'), '<!doctype html><link rel="stylesheet" href="../_sdk/lens.css"><script src="../_sdk/lens.js"></script><div id="o" style="padding:40px;font:24px sans-serif">zz</div><script>HBLens.onLoad((m) => { document.getElementById("o").textContent = "zz " + m.target.name; return { ok: 1 }; });</script>');
  const hot = await c.waitFor(`(() => { const f = window.__HB.ui.stage.frames()[0]; return f && f.lensId === 'zz-selftest' && f.ready && !f.pendingRender ? true : null; })()`, 15000);
  c.check('4 new lens folder hot-loads onto the stage', hot);
  fs.rmSync(dir, { recursive: true, force: true });
  await c.waitFor(`(() => { const f = window.__HB.ui.stage.frames()[0]; return f && f.lensId !== 'zz-selftest' ? true : null; })()`, 15000);

  /* 4b ----------------------------------------------------------------- a session-private lens (HUB/sessions/<sid>/lenses) */
  const sid0 = await S('return s.sid;');
  const pdir = path.join(c.hub, 'sessions', sid0, 'lenses', 'zz-private');
  fs.mkdirSync(pdir, { recursive: true });
  fs.writeFileSync(path.join(pdir, 'lens.json'), JSON.stringify({ id: 'zz-private', name: 'private lens', icon: '◆', version: '0.0.1', entry: 'view.html', priority: 98, match: { ext: ['.html'], glob: [], url: [], mime: [] }, capabilities: [] }));
  fs.writeFileSync(path.join(pdir, 'view.html'), '<!doctype html><link rel="stylesheet" href="../_sdk/lens.css"><script src="../_sdk/lens.js"></script><div class="lt-bar"><span class="lt-title" id="t">—</span><button class="lt-btn">ok</button></div><div id="o" style="padding:40px;font:24px sans-serif">private</div><script>HBLens.onLoad((m) => { document.getElementById("t").textContent = m.target.name; return { ok: 1 }; });</script>');
  const priv = await c.waitFor(`(() => { const f = window.__HB.ui.stage.frames()[0]; return f && f.lensId === 'zz-private' && f.ready && !f.pendingRender ? true : null; })()`, 15000);
  c.check('4b session-private lens hot-loads without a reload', priv);
  c.check('4b the SDK put it in compact chrome', priv && await c.js(`(() => { const d = window.__HB.ui.stage.frames()[0].el.contentDocument; return d.documentElement.getAttribute('data-chrome') === 'compact' && getComputedStyle(d.getElementById('t')).display === 'none' && d.querySelector('.lt-bar').title.includes('.html'); })()`));
  fs.rmSync(pdir, { recursive: true, force: true });
  await c.waitFor(`(() => { const f = window.__HB.ui.stage.frames()[0]; return f && f.lensId !== 'zz-private' ? true : null; })()`, 15000);

  /* 4c ----------------------------------------------------------------- relay over max_hops parks on its line; "continue" */
  await c.js(`window.__HB.store.api.patchSession({ auto: { relay: true, max_hops: 1 } })`);
  await typeInto(c, '.comp-input', 'selftest relay');
  await c.key('Enter');
  const parked = await c.waitFor(`(() => { const s = window.__HB.store; const e = s.topology.edges.find((x) => x.kind === 'reply' && x.held); const k = document.querySelector('.held-key'); return e && k ? { edge: e.from + '>' + e.to, key: k.dataset.from + '>' + k.dataset.to } : null; })()`, 25000);
  c.check('4c relay_paused:max_hops -> a stopped block on that line', parked && parked.edge === parked.key, parked);
  const sig = await S(`return (s.state.turns || []).flatMap((t) => t.signals || []).filter((x) => String(x).startsWith('relay_paused')).join(',');`);
  c.check('4c the kernel signalled relay_paused', /relay_paused/.test(sig || ''), sig);
  if (parked) {
    const before = await S(`return (s.state.turns || []).filter((t) => t.seat === s.root).length;`);
    await c.clickSel('.held-key');
    const resumed = await c.waitFor(`(() => { const s = window.__HB.store; return (s.state.turns || []).filter((t) => t.seat === s.root).length > ${before} && !document.querySelector('.held-key') ? true : null; })()`, 15000);
    c.check('4c continue runs the receiver and the block leaves the line', resumed);
  }
  await c.js(`window.__HB.store.api.patchSession({ auto: { relay: true, max_hops: 8 } })`);
  await c.waitFor(`!(window.__HB.store.state.turns || []).some((t) => t.status === 'running' || t.status === 'queued') || null`, 20000);

  /* 4d ----------------------------------------------------------------- a step whose bytes were never kept */
  const c0 = await c.rect('.tl-cell[data-n="0"]');
  if (c0) {
    await c.clickSel('.tl-cell[data-n="0"]');
    const gap = await c.waitFor(`!document.querySelector('.no-snap').hidden || null`, 8000);
    const why = await c.js(`(async () => { const s = window.__HB.store; const p = window.__HB.ui.stage.S.target.path; const r = await s.api.resolve(p, 0); return { stored: r.stored, exists: r.exists }; })()`);
    c.check('4d reviewing an unkept step shows the empty-page picture, not an error', gap && !(await c.js(`document.querySelector('.stage-err')`)), why);
    await c.clickSel('.tl-live');
    c.check('4d back to live hides it', await c.waitFor(`document.querySelector('.no-snap').hidden || null`, 8000));
  } else c.check('4d step 0 on the timeline', false, 'no step 0 cell');

  /* 4e ----------------------------------------------------------------- the same keys with a full conversation */
  c.check('4e conversation has messages', await c.js(`document.querySelectorAll('.chat-flow .jrow').length > 0`));
  await drives.workbenchChecks(c, '4e');

  /* 5 ------------------------------------------------------------------ archive -> read-only -> take out */
  const sid = await S('return s.sid;');
  await c.clickSel('.tb-session');
  await c.waitFor(`document.querySelector('.cab-card.current .archive-btn')`);
  await sleep(250);
  await c.js(`document.querySelector('.cab-card.current .archive-btn')?.scrollIntoView({ block: 'center' })`);
  await sleep(100);
  await c.clickSel('.cab-card.current .archive-btn');
  const archived = await c.waitFor(`document.body.classList.contains('archived') && document.querySelector('.cab-card.drawer[data-sid="${sid}"]') ? true : null`, 10000);
  c.check('5 archive: moved to the drawer, main view read-only', archived && await c.js(`document.querySelector('.comp-input').disabled`));
  await c.clickSel(`.cab-card.drawer[data-sid="${sid}"] .ngo-btn`);
  const back = await c.waitFor(`!document.body.classList.contains('archived') && document.querySelector('.cab-card.active[data-sid="${sid}"]') ? true : null`, 10000);
  c.check('5 take out: active again', back);

  /* 6 ------------------------------------------------------------------ destroy: only from the archive, needs the exact name */
  c.check('6 no delete key on a live session', await c.js(`!document.querySelector('.cab-card.active .del-btn')`));
  let other = await c.js(`document.querySelector('.cab-card.drawer:not(.current)')?.dataset.sid || null`);
  if (!other) { // archive another live session first: delete is the archive's job
    const live = await c.js(`document.querySelector('.cab-card.active:not(.current)')?.dataset.sid || null`);
    if (live) {
      await c.js(`document.querySelector('.cab-card.active[data-sid="${live}"] .archive-btn')?.scrollIntoView({ block: 'center' })`);
      await c.clickSel(`.cab-card.active[data-sid="${live}"] .archive-btn`);
      other = await c.waitFor(`document.querySelector('.cab-card.drawer[data-sid="${live}"]') ? ${JSON.stringify(live)} : null`, 10000);
    }
  }
  if (other) {
    await c.js(`document.querySelector('.cab-card.drawer[data-sid="${other}"] .del-btn')?.scrollIntoView({ block: 'center' })`);
    await c.clickSel(`.cab-card.drawer[data-sid="${other}"] .del-btn`);
    await c.waitFor(`document.querySelector('.hb-win[data-win="destroy"] .dd-in')`);
    const name = await c.js(`document.querySelector('.hb-win[data-win="destroy"] .dd-name').textContent`);
    await typeInto(c, '.hb-win[data-win="destroy"] .dd-in', name.slice(0, -1) + '×');
    c.check('6 wrong name keeps the red key locked', await c.js(`document.querySelector('.hb-win[data-win="destroy"] .danger-solid').disabled`));
    await typeInto(c, '.hb-win[data-win="destroy"] .dd-in', name);
    c.check('6 exact name unlocks it', await c.js(`!document.querySelector('.hb-win[data-win="destroy"] .danger-solid').disabled`));
    await c.clickSel('.hb-win[data-win="destroy"] .danger-solid');
    const gone = await c.waitFor(`(async () => { const r = await fetch('/api/sessions'); const j = await r.json(); return j.sessions.some((x) => x.title === ${JSON.stringify(name)}) ? null : true; })()`, 10000);
    c.check('6 destroyed', gone);
  } else c.check('6 destroy dialog', false, 'no second session');
  /* 7 ------------------------------------------------------------------ markdown fences & inline code */
  const mdCases = {
    rawA: '```python\ndef hi():\n    return "ok"\n\n\ndef bye():\n    return "done"\n```',
    srcA: '````markdown\n```python\ndef hi():\n    return "ok"\n\n\ndef bye():\n    return "done"\n```\n````',
    rawB: 'a = 1\n\n- x\n# y\n[pin] z',
    srcB: '- 示例：\n  ```python\n  a = 1\n\n  - x\n  # y\n  [pin] z\n  ```\n- 下一条',
    rawC: 'const x = 1;\n\n# y',
    srcC: '> 引用说明\n> ```js\n> const x = 1;\n>\n> # y\n> ```',
    srcD: '示范：\n````markdown\n```\n[pin] 这是示例\n```\n````',
    srcE: '用 ``a`b`` 和 `` `c` `` 表示反引号',
  };
  const mdRes = await c.js(`(async () => {
    const D = ${JSON.stringify(mdCases)};
    const { renderMarkdown } = await import('/ui/md.js');
    const { splitMarkers } = await import('/ui/util.js');
    const s = window.__HB.store;

    const shownA = s.shown(D.srcA, s.root || 'lead');
    const elA = renderMarkdown(shownA);
    const codesA = elA.querySelectorAll('.md-code');
    const langA = elA.querySelector('.md-lang')?.textContent;
    const textA = elA.querySelector('.md-pre code')?.textContent;
    let copiedA = null;
    const clip = navigator.clipboard;
    const origWrite = clip && clip.writeText;
    if (clip) clip.writeText = async (t) => { copiedA = t; };
    try {
      elA.querySelector('.md-copy')?.click();
      await new Promise((r) => setTimeout(r, 20));
    } finally {
      if (clip && origWrite) clip.writeText = origWrite;
    }
    const a = codesA.length === 1 && langA === 'markdown' && textA === D.rawA && copiedA === D.rawA;

    const elB = renderMarkdown(D.srcB);
    const b = elB.querySelectorAll('ul.md-list').length === 1
      && elB.querySelectorAll('ul.md-list > li').length === 2
      && elB.querySelectorAll('ul.md-list > li .md-code').length === 1
      && elB.querySelector('ul.md-list > li .md-pre code')?.textContent === D.rawB;

    const elC = renderMarkdown(D.srcC);
    const cOk = elC.querySelectorAll('blockquote.md-quote').length === 1
      && elC.querySelectorAll('blockquote.md-quote .md-code').length === 1
      && elC.querySelector('blockquote.md-quote .md-lang')?.textContent === 'js'
      && elC.querySelector('blockquote.md-quote .md-pre code')?.textContent === D.rawC;

    const spD = splitMarkers(D.srcD, ['pin', 'worklog', 'ask', 'propose']);
    const shownD = s.shown(D.srcD, s.root || 'lead');
    const d = spD.markers.length === 0 && spD.body.includes('[pin] 这是示例') && shownD.includes('[pin] 这是示例');

    const elE = renderMarkdown(D.srcE);
    const icsE = [...elE.querySelectorAll('code.md-ic')].map((x) => x.textContent);
    const e = icsE.length === 2 && icsE[0] === 'a\x60b' && icsE[1] === '\x60c\x60';

    return { a, b, c: cOk, d, e, detail: { langA, textA, copiedA, icsE, markersD: spD.markers.length } };
  })()`);
  c.check('7a markdown 4-backtick fence wrapping 3-backtick python & copy', mdRes && mdRes.a, mdRes?.detail);
  c.check('7b markdown code block inside list item preserves blank/- x/# y/[pin] z', mdRes && mdRes.b);
  c.check('7c markdown code block inside blockquote', mdRes && mdRes.c);
  c.check('7d markdown 4-backtick fence wrapping [pin] stays body text', mdRes && mdRes.d, mdRes?.detail);
  c.check('7e markdown double-backtick inline code', mdRes && mdRes.e, mdRes?.detail);

  /* 8 ------------------------------------------------------------------ Wave C2 regressions */
  const c2Res = await c.js(`(async () => {
    const s = window.__HB.store;
    const stopBtn = document.querySelector('.comp-stop-btn');
    const sendBtn = document.querySelector('.send-btn');
    const aSplit = !!(stopBtn && sendBtn && stopBtn !== sendBtn && !sendBtn.classList.contains('stop'));
    const bCursors = !document.body.classList.contains('ngo-cursors');

    const inp = document.querySelector('.comp-input');
    const prevVal = inp ? inp.value : '';
    let cIme = false;
    if (inp) {
      inp.value = 'ime-draft-stay';
      const evComp = new KeyboardEvent('keydown', { key: 'Enter', isComposing: true, bubbles: true, cancelable: true });
      inp.dispatchEvent(evComp);
      const ev229 = new KeyboardEvent('keydown', { key: 'Enter', keyCode: 229, which: 229, bubbles: true, cancelable: true });
      Object.defineProperty(ev229, 'keyCode', { get: () => 229 });
      inp.dispatchEvent(ev229);
      await new Promise((r) => setTimeout(r, 60));
      cIme = inp.value === 'ime-draft-stay';
      inp.value = prevVal;
      inp.dispatchEvent(new Event('input', { bubbles: true }));
    }

    const beforeTask = document.querySelector('.task-h[data-seat]') || document.querySelector('.tl-cell[data-n]');
    const targetSeat = beforeTask?.dataset?.seat || s.root;
    window.__HB.ui.stage.hint(targetSeat);
    const afterTask = document.querySelector('.task-h[data-seat]') || document.querySelector('.tl-cell[data-n]');
    const hintedOn = !!beforeTask && (!beforeTask.dataset.seat || beforeTask.dataset.seat !== targetSeat || afterTask.classList.contains('hint'));
    window.__HB.ui.stage.hint(null);
    const hintedOff = !!afterTask && !afterTask.classList.contains('hint');
    const dHint = !!(beforeTask && beforeTask === afterTask && hintedOn && hintedOff);

    const origSid = s.sid;
    window.__HB_NO_RELOAD = 1;
    const tmp = await s.api.createSession({ title: 'selftest-switch', cwd: s.session.cwd });
    const switchedTo = await s.switchSession(tmp.id);
    const atTmp = s.sid === tmp.id && window.__HB_NO_RELOAD === 1;
    const switchedBack = await s.switchSession(origSid);
    const atOrig = s.sid === origSid && window.__HB_NO_RELOAD === 1;
    await s.api.archive(tmp.id, true);
    await s.api.destroy(tmp.id);
    const eSwitch = !!(switchedTo && atTmp && switchedBack && atOrig);

    return { aSplit, bCursors, cIme, dHint, eSwitch, tmp: tmp.id };
  })()`);
  c.check('8a split composer stop button separate from send button', c2Res && c2Res.aSplit);
  c.check('8b native cursors (no ngo-cursors class)', c2Res && c2Res.bCursors);
  c.check('8c IME composing Enter guard keeps draft intact', c2Res && c2Res.cIme);
  c.check('8d in-place stage.hint preserves .art DOM identity', c2Res && c2Res.dHint);
  c.check('8e zero-reload switchSession switches and returns cleanly', c2Res && c2Res.eSwitch, c2Res?.tmp);

  /* 9 ------------------------------------------------------------------ Wave E2 UX & slot arbitration */
  const e2Res = await c.js(`(async () => {
    const s = window.__HB.store;
    const { cacheTemp, thermo } = await import('/ui/seatviz.js');
    const apprBtn = document.querySelector('.tb-approvals');
    const aBtnVis = !!(apprBtn && !apprBtn.hidden);
    if (apprBtn) apprBtn.click();
    await new Promise((r) => setTimeout(r, 80));
    const ovWin = !!document.querySelector('.hb-win[data-win="approvals"]');
    if (ovWin) window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await new Promise((r) => setTimeout(r, 60));

    const testSeat = s.topology.seats.find((x) => x.id !== s.root)?.id || s.root;
    const L = s.liveFor('t-selftest-slot', testSeat);
    s.applyLive(L, { i: 1, ev: 'rate_limit_backoff', data: { retry_after_sec: 12 } });
    const r50 = s.seatSlotStatus(testSeat)?.rank;
    s.applyLive(L, { i: 2, ev: 'stall_warning', text: 'stalled', data: {} });
    const r40 = s.seatSlotStatus(testSeat)?.rank;
    s.applyLive(L, { i: 3, ev: 'waiting_workspace', data: {} });
    const r30 = s.seatSlotStatus(testSeat)?.rank;
    s.applyLive(L, { i: 4, ev: 'protocol_error', text: 'bad frame', data: {} });
    const r20 = s.seatSlotStatus(testSeat)?.rank;
    s.applyLive(L, { i: 5, ev: 'auth_or_captcha_needed', text: 'captcha', data: {} });
    s.emit('live', L, null);
    await new Promise((r) => setTimeout(r, 40));
    const r10 = s.seatSlotStatus(testSeat)?.rank;
    const nSubTxt = document.querySelector('.node[data-seat="' + testSeat + '"] .n-sub')?.textContent || '';
    s.live.delete('t-selftest-slot');
    s.emit('live', L, null);

    const Linj = s.liveFor('t-selftest-inj', testSeat);
    s.applyLive(Linj, { i: 1, ev: 'inject_written', data: { seq: 999991 } });
    const dWritten = s.deliveryState(999991);
    s.applyLive(Linj, { i: 2, ev: 'inject_acked', data: { seq: 999991 } });
    const dInjected = s.deliveryState(999991);
    const origSeats = s.state.seats;
    const seatObj = origSeats.find((x) => x.id === testSeat);
    if (seatObj) seatObj.queue = [...(seatObj.queue || []), { seq: 999992 }];
    s.applyLive(Linj, { i: 3, ev: 'inject_requeued', data: { seq: 999992 } });
    const dRequeued = s.deliveryState(999992);
    if (seatObj) seatObj.queue = (seatObj.queue || []).filter((x) => x.seq !== 999992);
    s.live.delete('t-selftest-inj');

    const ct = cacheTemp({ harness: 'codex', cache: 'unknown', lease: { handle: 'h-x' } }, s.adapters);
    const th = thermo(ct);

    return {
      a: aBtnVis && ovWin,
      b: r50 === 50 && r40 === 40 && r30 === 30 && r20 === 20 && r10 === 10 && (!document.querySelector('.node[data-seat="' + testSeat + '"]') || nSubTxt.includes('待验证')),
      c: dWritten === 'written' && dInjected === 'injected' && dRequeued === 'requeued',
      d: ct.bucket === 'unknown' && th === null,
    };
  })()`);
  const shellJson = JSON.parse(fs.readFileSync(path.join(__dirname, 'shell.json'), 'utf8'));
  c.check('9a topbar approvals/overview always reachable when pending == 0', e2Res && e2Res.a);
  c.check('9b seatSlotStatus 4-layer priority arbitration and topo .n-sub slot', e2Res && e2Res.b);
  c.check('9c deliveryState handles written / injected / requeued 3-state transitions', e2Res && e2Res.c);
  c.check('9d unknown cache TTL avoids cold snowflake rendering', e2Res && e2Res.d);
  c.check('9e app/shell.json contains no tutorial hidden copy', !('hidden' in (shellJson.words || {})));

  c.check('elapsed', true, Math.round((Date.now() - t0) / 1000) + 's');
  return c.done();
}
module.exports = { run };
