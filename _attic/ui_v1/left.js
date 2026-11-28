// Left column · seats + conversation with the selected seat + composer.
import { h, fill, swap, autoStick, fmtTokens, fmtDur, seatStyle, guard, toast, popover, closePopovers, modal, debounce, armed } from './util.js';
import { entryView, liveTurnView } from './entry.js';

const ACCESS_HINTS = ['read', 'write', 'full']; // the three access tiers every adapter maps (ARCHITECTURE.md §3)

// Suggestions only (datalist): harness names and model/effort hints come from kit/adapters.json plus whatever the
// seats already in this session use. Nothing here is a whitelist; the inputs take any string.
function datalists(store) {
  const dl = (id, xs) => h('datalist', { id }, [...new Set(xs.filter(Boolean))].map((x) => h('option', { value: x })));
  const ads = store.adapters || {};
  const seats = store.seats || [];
  return [dl('dl-harness', [...Object.keys(ads), ...seats.map((s) => s.harness)]),
    dl('dl-model', [...Object.values(ads).flatMap((a) => a.models || []), ...seats.map((s) => s.model)]),
    dl('dl-effort', [...Object.values(ads).flatMap((a) => a.efforts || []), ...seats.map((s) => s.effort)]),
    dl('dl-access', ACCESS_HINTS)];
}

const metric = (s, k) => (s[k] !== undefined ? s[k] : s.metrics ? s.metrics[k] : undefined);
const CACHE_TXT = { hot: '热', cold: '冷', none: '无' };

export function initLeft(root, store) {
  const api = store.api;
  const strip = h('div.seat-grid');
  const chat = h('div.chat.scroll');
  const chatHead = h('div.chat-head');
  const previewEl = h('div.preview');
  const overrideModel = h('input.mono', { list: 'dl-model', placeholder: '本回合模型（留空沿用）' });
  const overrideEffort = h('input.mono', { list: 'dl-effort', placeholder: '档位' });
  const overrideRow = h('div.override', { hidden: true },
    h('span.ov-lbl', '本回合'), overrideModel, overrideEffort,
    h('button.icon-btn', { title: '取消本回合覆盖', onclick: () => { overrideModel.value = ''; overrideEffort.value = ''; overrideRow.hidden = true; } }, '×'));
  const ta = h('textarea.composer-text', { rows: 3, placeholder: '交代一句…（Ctrl+Enter 发送）' });
  const runToggle = h('input', { type: 'checkbox', checked: true });
  const toChip = h('span.to-chip');
  const sendBtn = h('button.btn.primary.send', { title: 'Ctrl+Enter' }, '发送');
  const composer = h('div.composer', previewEl, overrideRow, ta,
    h('div.composer-foot', toChip,
      h('label.check', { title: '关掉则只记入黑板，不唤起回合' }, runToggle, '唤起回合'),
      h('span.grow'), h('span.kbd', 'Ctrl', '+', 'Enter'), sendBtn));

  root.append(
    h('div.col-head', h('span.col-title', '主控对话'), h('span.col-tag', 'SEATS'), h('span.grow'),
      h('button.ghost-btn', { title: '新增席位', onclick: () => seatForm(null) }, '＋ 席位')),
    strip, chatHead, chat, composer, h('div', { hidden: true }, datalists(store)));

  /* ---------- seats */
  function seatCard(s) {
    const sel = store.selectedSeat === s.id;
    const lead = store.lead === s.id;
    const running = store.isRunning(s.id);
    const cache = metric(s, 'cache') || (s.lease && s.lease.handle ? 'cold' : 'none');
    const hit = metric(s, 'cache_hit');
    const idle0 = metric(s, 'idle_sec');
    const idle = idle0 == null || running ? idle0 : idle0 + (Date.now() - seatsStamp) / 1000;
    const ctx = metric(s, 'ctx_tokens');
    const menuBtn = h('button.seat-menu', { title: '席位操作', onclick: (e) => { e.stopPropagation(); seatMenu(s, menuBtn); } }, '⋯');
    return h('div.seat', {
      class: `${sel ? 'sel' : ''} ${running ? 'running' : ''} cache-${cache}`,
      style: seatStyle(s.id), tabindex: 0, title: `点选：输入框发给 ${s.id}`,
      onclick: () => store.select(s.id),
      onkeydown: (e) => { if (e.key === 'Enter') store.select(s.id); },
    },
      h('div.seat-l1',
        h('span.seat-id', s.label && s.label !== s.id ? s.label : s.id),
        lead ? h('span.lead-tag', { title: 'session.lead：左栏输入框默认发给它' }, '主控') : null,
        h('span.seat-hm.mono', { title: 'harness · model · effort（原样透传）' }, h('b', s.harness || '?'), ' · ', s.model || '默认模型', ' · ', s.effort || '默认档'),
        h('span.grow'),
        running ? h('span.run-tag', h('i'), '在跑') : null,
        menuBtn),
      h('div.seat-l2.mono',
        h('span.m-ctx', { title: '租约上下文体积' }, h('b', fmtTokens(ctx || 0)), ' ctx'),
        h('span.cache', { class: cache, title: cache === 'none' ? '无租约：下回合新起句柄' : cache === 'hot' ? '缓存热：闲置未超过适配器 TTL' : '缓存冷：闲置已超过 TTL' }, `缓存${CACHE_TXT[cache] || cache}`),
        h('span', { title: '上轮缓存命中率 cache_read/(input+cache_read+cache_write)' }, '命中 ', h('b', hit == null ? '—' : Math.round(hit * 100) + '%')),
        h('span', { title: '闲置时长' }, '闲置 ', h('b', running ? '—' : idle == null ? '—' : fmtDur(idle))),
        s.lease && s.lease.turns != null ? h('span', { title: '当前租约已跑回合数' }, h('b', s.lease.turns), ' 回合') : null));
  }
  let seatsStamp = Date.now();
  function paintSeats() {
    if (!store.seats.length) {
      swap(strip, h('div.empty', '还没有席位。', h('button.link', { onclick: () => seatForm(null) }, '新增一个')));
    } else swap(strip, store.seats.map(seatCard));
    const s = store.seat(store.selectedSeat);
    fill(toChip, h('span.muted', '发给'), h('span.who', { style: seatStyle(store.selectedSeat) }, store.selectedSeat || '—'));
    fill(chatHead, 
      h('span.muted', '你 ⇄ '), h('span.who', { style: seatStyle(store.selectedSeat) }, store.selectedSeat || '—'),
      s ? h('span.chat-sub.mono', s.lease && s.lease.handle ? `租约 ${String(s.lease.handle).slice(0, 14)} · ${s.lease.turns ?? 0} 回合` : '无租约') : null,
      h('span.grow'),
      s && store.isRunning(s.id) ? h('button.ghost-btn.danger', { onclick: () => guard(api.stop(s.id), `已请求停止 ${s.id}`) }, '停') : null);
    sendBtn.disabled = !s;
  }

  function seatMenu(s, anchor) {
    const item = (label, fn, cls = '') => h('button.menu-item', { class: cls, onclick: () => { closePopovers(); fn(); } }, label);
    const releaseBtn = h('button.menu-item', '新租约（弃当前句柄）');
    armed(releaseBtn, '再点一次确认弃租约', () => { closePopovers(); guard(api.release(s.id, 'manual'), `${s.id} 下回合将起新句柄`); });
    popover(anchor, h('div.menu',
      h('div.menu-cap.mono', `${s.id} · ${s.harness || '?'}`),
      item('发言', () => { store.select(s.id); ta.focus(); }),
      item('本回合换模型与档位', () => { store.select(s.id); overrideRow.hidden = false; overrideModel.value = ''; overrideEffort.value = ''; overrideModel.placeholder = s.model || '模型'; overrideEffort.placeholder = s.effort || '档位'; overrideModel.focus(); }),
      store.lead !== s.id ? item('设为主控', () => guard(api.patchSession({ lead: s.id }).then(() => store.refreshState()), `主控已改为 ${s.id}`)) : null,
      s.lease && s.lease.handle ? releaseBtn : null,
      store.isRunning(s.id) ? item('停', () => guard(api.stop(s.id), `已请求停止 ${s.id}`), 'danger') : null,
      item('编辑席位', () => seatForm(s))), { align: 'right' });
  }

  function seatForm(s) {
    const isNew = !s;
    const v = s || { access: 'write', effort: '', scope: 'addressed', mounts: ['kit/harnesses.md'], cwd: store.session?.cwd || '' };
    const field = (label, input, hint) => h('label.field', h('span.f-lbl', label), input, hint ? h('span.f-hint', hint) : null);
    const id = h('input.mono', { value: v.id || '', disabled: !isNew, placeholder: '如 sol', required: true });
    const harness = h('input.mono', { value: v.harness || '', list: 'dl-harness', placeholder: '自由填写，如 claude' });
    const model = h('input.mono', { value: v.model || '', list: 'dl-model', placeholder: '原样透传' });
    const effort = h('input.mono', { value: v.effort || '', list: 'dl-effort', placeholder: '原样透传' });
    const cwd = h('input.mono', { value: v.cwd || '', placeholder: '绝对路径' });
    const access = h('input.mono', { value: v.access || '', list: 'dl-access', placeholder: 'read / write / full' });
    const scope = h('input.mono', { value: v.scope || 'addressed', list: 'dl-scope', placeholder: 'addressed / all' });
    const mounts = h('textarea.mono', { rows: 2, placeholder: '一行一个，如 kit/harnesses.md' }, (v.mounts || []).join('\n'));
    const err = h('div.form-err');
    const save = h('button.btn.primary', isNew ? '新增' : '保存');
    const del = !isNew ? h('button.btn.danger', '删除席位') : null;
    const m = modal(isNew ? '新增席位' : `编辑席位 · ${s.id}`, [
      h('datalist#dl-scope', h('option', { value: 'addressed' }), h('option', { value: 'all' })),
      h('div.form-grid',
        field('id', id), field('harness', harness, 'kit/adapters.json 里的条目名'),
        field('model', model), field('effort', effort),
        field('cwd', cwd), field('access', access),
        field('scope', scope, 'all = 看全板（主控用）'),
        field('mounts', mounts, '新租约时原文带入')),
      err,
      h('div.modal-foot', del, h('span.grow'), save),
    ]);
    if (del) armed(del, '再点一次确认删除', async () => { const r = await guard(api.deleteSeat(s.id), `已删除 ${s.id}`); if (r !== undefined) { m.close(); store.refreshState(); } });
    save.addEventListener('click', async () => {
      const body = {
        harness: harness.value.trim(), model: model.value.trim(), effort: effort.value.trim(),
        cwd: cwd.value.trim(), access: access.value.trim(), scope: scope.value.trim() || 'addressed',
        mounts: mounts.value.split(/\n|,/).map((x) => x.trim()).filter(Boolean),
      };
      if (isNew) { body.id = id.value.trim(); if (!body.id) { err.textContent = 'id 必填'; return; } }
      if (!body.harness) { err.textContent = 'harness 必填'; return; }
      save.disabled = true;
      try {
        if (isNew) await api.addSeat(body); else await api.patchSeat(s.id, body);
        m.close(); store.refreshState();
        if (isNew) store.select(body.id);
      } catch (e) { err.textContent = e.message; } finally { save.disabled = false; }
    });
    (isNew ? id : harness).focus();
  }

  /* ---------- chat (you ⇄ selected seat) */
  function involves(e, sid) {
    const to = Array.isArray(e.to) ? e.to : [];
    if (e.from === 'you') return to.includes(sid);
    if (e.from === sid) return to.includes('you') || to.includes('*') || !to.length;
    return false;
  }
  function paintChat() {
    const sid = store.selectedSeat;
    const rows = store.entries.filter((e) => involves(e, sid)).slice(-200).map((e) => entryView(e, store, { to: false }));
    const live = [...store.live.values()].filter((t) => t.seat === sid).map(liveTurnView);
    if (!rows.length && !live.length) rows.push(h('div.empty.chat-empty', sid ? `还没有和 ${sid} 的往来。` : '先新增一个席位。', h('br'), h('span.muted', '左上角点选席位即换收件人；Ctrl+Enter 发送。')));
    swap(chat, [rows, live]);
    stickChat(chatSeat !== sid);
    chatSeat = sid;
  }
  let chatSeat = null;
  const stickChat = autoStick(chat);
  const paintLive = debounce(paintChat, 60);

  /* ---------- preview (§4 /seats/<id>/preview) */
  let previewSeq = 0;
  const refreshPreview = debounce(async () => {
    const sid = store.selectedSeat;
    if (!sid || !store.seat(sid)) { fill(previewEl, h('span.muted', '未选席位')); return; }
    const my = ++previewSeq;
    try {
      const p = await api.preview(sid, ta.value);
      if (my !== previewSeq) return;
      const fresh = p.mode === 'fresh';
      const cache = p.cache;
      const idle = p.idle_sec;
      fill(previewEl, 
        h('span.pv-k', '预计带入'), h('b.mono', `≈ ${fmtTokens(p.est_tokens)}`), h('span.muted', ' tokens'),
        h('span.dotsep'),
        h('span', { class: fresh ? 'pv-fresh' : 'pv-resume' }, fresh ? '新租约（喂全量黑板）' : '续租约（只喂增量）'),
        h('span.dotsep'),
        cache === 'hot' ? h('span.cache.hot', `缓存热${idle != null ? ' · 闲置 ' + fmtDur(idle) : ''}`)
          : cache === 'cold' ? h('span.cache.cold', `缓存已闲置冷掉 ${fmtDur(idle)}`)
            : h('span.cache.none', '无缓存'),
        p.lease_ctx_tokens ? h('span.muted.mono', ` · 租约内 ${fmtTokens(p.lease_ctx_tokens)}`) : null);
      previewEl.title = `prompt ${p.prompt_chars ?? '?'} 字符`;
    } catch (e) {
      if (my !== previewSeq) return;
      fill(previewEl, h('span.muted', `预计带入不可用：${e.message}`));
    }
  }, 280);
  setInterval(() => { if (document.visibilityState === 'visible') refreshPreview(); }, 15000);

  /* ---------- send */
  async function send() {
    const sid = store.selectedSeat;
    const text = ta.value.trim();
    if (!sid || !text) { if (!text) ta.focus(); return; }
    const body = { to: [sid], text, run: runToggle.checked };
    if (!overrideRow.hidden) {
      if (overrideModel.value.trim()) body.model = overrideModel.value.trim();
      if (overrideEffort.value.trim()) body.effort = overrideEffort.value.trim();
    }
    sendBtn.disabled = true;
    try {
      await api.say(body);
      ta.value = '';
      overrideRow.hidden = true; overrideModel.value = ''; overrideEffort.value = '';
      refreshPreview();
    } catch (e) { toast(`发送失败：${e.message}`); }
    finally { sendBtn.disabled = false; ta.focus(); }
  }
  sendBtn.addEventListener('click', send);
  ta.addEventListener('keydown', (e) => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); send(); } });
  ta.addEventListener('input', refreshPreview);

  store.on('seats', () => { seatsStamp = Date.now(); paintSeats(); refreshPreview(); });
  store.on('select', () => { paintSeats(); paintChat(); refreshPreview(); });
  store.on('entries', paintChat);
  store.on('live', paintLive);
  store.on('compose', (text) => { ta.value = text; ta.focus(); refreshPreview(); });
  paintSeats(); paintChat(); refreshPreview();
  // live idle counters
  setInterval(() => { if (!document.querySelector('.popover')) paintSeats(); }, 10000);
}
