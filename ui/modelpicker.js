// 厂商 → 模型 → 档位: one picker for every place a seat's model is chosen (new session, seat form, the root card,
// a one-off run). Everything it lists comes from GET /api/adapters: a harness's vendor / label, its model_catalog
// (falling back to the plain `models` list), each model's efforts / default_effort (falling back to the harness's
// `efforts`). A harness someone adds to HUB/adapters.json shows up here with no code change; any model id that is
// not listed can still be typed in and is passed through as it is.
import { h, fill, clamp } from './util.js';
import { anchoredPopup } from './windows.js';

/** The model list of one adapter: model_catalog when it has one, else the plain `models` strings. */
export function catalogOf(ad) {
  const cat = Array.isArray(ad?.model_catalog) ? ad.model_catalog : [];
  const rows = cat.length ? cat : (Array.isArray(ad?.models) ? ad.models : []);
  return rows.map((m) => (typeof m === 'string' ? { id: m } : m)).filter((m) => m && m.id != null).map((m) => ({ ...m, id: String(m.id) }));
}
function matchesModelId(m, id) {
  return m.id === id || Object.values(m.effort_models || {}).includes(id);
}
export function modelOf(ad, id) {
  if (!id) return null;
  return catalogOf(ad).find((m) => matchesModelId(m, id) || m.base_id === id) || null;
}
/** The efforts on offer for a model: its own list, else the adapter's. */
export function effortsOf(ad, modelId) {
  const m = modelOf(ad, modelId);
  if (m && Array.isArray(m.efforts)) return m.efforts.map(String);
  return Array.isArray(ad?.efforts) ? ad.efforts.map(String) : [];
}
export function effortOfModel(ad, modelId, seatEffort = '') {
  const m = modelOf(ad, modelId);
  if (m?.effort_models) {
    const hit = Object.entries(m.effort_models).find(([, v]) => v === modelId);
    return hit ? hit[0] : '';
  }
  return seatEffort || '';
}
export function vendorName(adapters, harness) { const ad = adapters?.[harness]; return (ad && (ad.vendor || ad.label)) || harness || ''; }
export function modelName(adapters, harness, model) { const m = modelOf(adapters?.[harness], model); return (m && (m.label || m.id)) || model || ''; }
/** A seat's name follows its model only when nobody named it: no nickname flag, and the name is empty or just the
 *  name of the model it runs now. A name the lead gave with `hb seat --label`, or one typed in a form, stays. */
export function labelFollowsModel(adapters, s) {
  if (!s || s.custom_label) return false;
  return !s.label || s.label === s.model || s.label === modelName(adapters, s.harness, s.model);
}
/** A short human label for a seat's model: "Vendor · Model" (+ " · effort" when given). */
export function modelDisplay(adapters, harness, model, effort) {
  const eff = effortOfModel(adapters?.[harness], model, effort);
  return [vendorName(adapters, harness), modelName(adapters, harness, model) || '默认模型', eff || null].filter(Boolean).join(' · ');
}
/** "500K" / "1M" from a token count. */
export function ctxLabel(n) {
  const x = Number(n);
  if (!Number.isFinite(x) || x <= 0) return '';
  if (x >= 1e6) return (Math.round(x / 1e5) / 10).toString().replace(/\.0$/, '') + 'M';
  return Math.round(x / 1000) + 'K';
}
/** Access profiles of an adapter as [{key, label, desc, lock}]: access_meta when given, else the bare names. */
export function accessOf(ad) {
  const names = Array.isArray(ad?.access) ? ad.access.map(String) : Object.keys(ad?.access || {});
  const meta = ad?.access_meta || {};
  const keys = [...new Set([...Object.keys(meta).filter((k) => !names.length || names.includes(k)), ...names])];
  return keys.map((k) => ({ key: k, label: meta[k]?.label || k, desc: meta[k]?.desc || '', lock: meta[k]?.lock || null }));
}

/**
 * createModelPicker({adapters, harness, model, effort, onChange, compact, lockHarness}) -> {el, value, set(v)}
 * lockHarness: only the seat's own harness is offered (a one-off run can change model / effort, not the vendor).
 * value = {harness, model, effort}; model / effort are '' when left to the harness's own default.
 */
export function createModelPicker({ adapters = {}, quotas = null, harness = '', model = '', effort = '', onChange = null, onConfigureApi = null, onRefreshModels = null, compact = false, lockHarness = false } = {}) {
  let ads = adapters || {};
  const V = { harness: harness || Object.keys(ads).find((k) => ads[k]?.available !== false) || '', model: model || '', effort: effort || '' };
  const vendorsEl = h('div.mp-vendors', { role: 'listbox' });
  const searchIn = h('input.ngo-input.mp-search', { spellcheck: false, placeholder: '搜索或输入模型 ID…' });
  const apiBarEl = h('div.mp-api-bar', { hidden: true });
  const listEl = h('div.mp-list', { role: 'listbox' });
  const effortsEl = h('div.ngo-seg.mp-efforts', { role: 'radiogroup' });
  const effHint = h('span.mp-eff-none');
  const effortRow = h('div.mp-effort', h('span.mp-h', '档位'), effortsEl, effHint);
  const el = h(`div.mp${compact ? '.compact' : ''}${lockHarness ? '.locked' : ''}`,
    h('div.mp-cols',
      h('div.mp-col.mp-col-v', h('div.mp-h', '厂商'), vendorsEl),
      h('div.mp-col.mp-col-m', h('div.mp-h', '模型'), apiBarEl, searchIn, listEl)),
    effortRow);

  const adOf = () => ads[V.harness] || {};
  const emit = () => { if (onChange) onChange({ ...V }); };
  const harnessKeys = () => {
    if (lockHarness) return V.harness ? [V.harness] : [];
    const keys = Object.keys(ads);
    if (V.harness && !keys.includes(V.harness)) keys.push(V.harness); // a harness the kernel no longer lists still shows
    return keys;
  };
  /** After the model changed: clear unsupported or stale effort and leave it to the CLI default unless chosen explicitly. */
  function settleEffort(fromModel) {
    const ad = adOf();
    const m = modelOf(ad, V.model);
    if (m?.effort_models) { V.effort = ''; return; }
    const offered = effortsOf(ad, V.model);
    if (!offered.length || fromModel) V.effort = '';
    else if (V.effort && !offered.includes(V.effort)) V.effort = '';
  }

  function vendorQuotaBadge(k, ad) {
    if (ad?.api_auth) return ad.api_auth.configured ? 'API 已就绪' : '未配 Key';
    if (!ad?.capabilities?.quota) return '';
    if (!Array.isArray(quotas) || !quotas.length) return '';
    const own = quotas.flatMap((x) => x.pools || []).filter((p) => p.harness === k);
    const active = own.filter((p) => p.status_state !== 'unknown' && p.used_ratio != null
      && (!p.resets_at || !(Date.parse(p.resets_at) <= Date.now())));
    let poolSet = active;
    if (k === 'agy') {
      const gemini = active.filter((p) => /^gemini models\b/i.test(p.window_name || ''));
      if (gemini.length) poolSet = gemini;
    }
    if (!poolSet.length) return '额度 —';
    const used = Math.max(...poolSet.map((p) => Number(p.used_ratio || 0)));
    const rem = Math.max(0, Math.min(100, Math.round((1 - used) * 100)));
    return `余 ${rem}%`;
  }
  function paintVendors() {
    fill(vendorsEl, harnessKeys().map((k) => {
      const ad = ads[k] || {};
      const main = ad.vendor || k;
      const subBase = ad.label && ad.label !== main ? ad.label : (main !== k ? k : '');
      const qTxt = vendorQuotaBadge(k, ad);
      const sub = [subBase, qTxt].filter(Boolean).join(' · ');
      const disabled = ad.available === false;
      const b = h('button.mp-vendor', { type: 'button', role: 'option', disabled, 'aria-selected': String(k === V.harness), dataset: { harness: k } },
        h('span.mp-v-name', disabled ? main + '（未安装）' : main), sub ? h('span.mp-v-sub', sub) : null);
      b.onclick = () => {
        if (disabled || k === V.harness) return;
        V.harness = k;
        searchIn.value = '';
        const cat = catalogOf(ads[k]);
        if (!modelOf(ads[k], V.model)) {
          const first = cat[0];
          V.model = first?.effort_models ? (first.effort_models[first.default_effort] || first.id) : (first?.id || '');
        }
        settleEffort(true);
        paint(); emit();
      };
      return b;
    }));
  }
  function paintModels() {
    const ad = adOf();
    const cat = catalogOf(ad);
    const curM = modelOf(ad, V.model);
    const q = searchIn.value.trim();
    const ql = q.toLowerCase();
    const rows = q ? cat.filter((m) => [m.id, m.base_id, m.label, m.desc, ...Object.values(m.effort_models || {})].some((s) => String(s || '').toLowerCase().includes(ql))) : cat;
    const exact = q && cat.some((m) => matchesModelId(m, q));
    const items = rows.map((m) => {
      const ctx = ctxLabel(m.ctx_window);
      const codeId = m.base_id || m.id;
      const b = h('button.mp-model', { type: 'button', role: 'option', 'aria-selected': String(curM?.id === m.id), dataset: { model: m.id } },
        h('span.mp-m-top', h('span.mp-m-name', m.label || codeId), m.label && m.label !== codeId ? h('code.mp-m-id', codeId) : null, ctx ? h('span.mp-m-ctx', ctx) : null),
        m.desc ? h('span.mp-m-desc', m.desc) : null);
      b.onclick = () => {
        if (m.effort_models) {
          const t0 = m.default_effort || (m.efforts || [])[0] || '';
          V.model = (t0 && m.effort_models[t0]) || m.id;
          V.effort = '';
        } else {
          V.model = m.id;
          settleEffort(true);
        }
        paint(); emit();
      };
      return b;
    });
    if (q && !exact) {
      items.push(h('button.mp-model.mp-custom-opt', { type: 'button', role: 'option', 'aria-selected': String(q === V.model), dataset: { model: q },
        onclick: () => { V.model = q; settleEffort(false); paint(); emit(); } },
      h('span.mp-m-top', h('span.mp-m-name', '使用'), h('code.mp-m-id', q))));
    }
    fill(listEl, items.length ? items : h('div.mp-empty', '无匹配模型'));
  }
  function paintEfforts() {
    const ad = adOf();
    const m = modelOf(ad, V.model);
    const offered = effortsOf(ad, V.model);
    if (m?.effort_models) {
      if (!offered.length) {
        effortRow.hidden = true;
        fill(effortsEl);
        effHint.textContent = '';
        return;
      }
      effortRow.hidden = false;
      const curTier = effortOfModel(ad, V.model, '');
      fill(effortsEl, offered.map((x) => h('button', {
        type: 'button', role: 'radio', 'aria-checked': String(x === curTier), dataset: { effort: x },
        onclick: () => { V.model = m.effort_models[x] || V.model; V.effort = ''; paint(); emit(); },
      }, x)));
      effHint.textContent = V.model;
      return;
    }
    if (!offered.length && !V.effort) {
      effortRow.hidden = true;
      fill(effortsEl);
      effHint.textContent = '';
      return;
    }
    effortRow.hidden = false;
    const all = V.effort && !offered.includes(V.effort) ? [...offered, V.effort] : offered;
    fill(effortsEl,
      h('button', { type: 'button', role: 'radio', 'aria-checked': String(!V.effort), dataset: { effort: '' }, onclick: () => { V.effort = ''; paintEfforts(); emit(); } }, '默认'),
      all.map((x) => h('button', { type: 'button', role: 'radio', 'aria-checked': String(x === V.effort), dataset: { effort: x }, onclick: () => { V.effort = x; paintEfforts(); emit(); } }, x)));
    effHint.textContent = !V.effort ? (m?.default_effort ? `默认 (${m.default_effort})` : '默认') : '';
  }
  function paintApiBar() {
    const ad = adOf();
    const auth = ad?.api_auth;
    if (!auth) {
      apiBarEl.hidden = true;
      fill(apiBarEl);
      return;
    }
    apiBarEl.hidden = false;
    apiBarEl.classList.toggle('unconfigured', !auth.configured);
    if (!auth.configured) {
      fill(apiBarEl,
        h('span.mp-api-msg', `尚未配置 ${ad.label || V.harness} 的 API Key`),
        onConfigureApi ? h('button.ngo-btn.mp-api-btn', { type: 'button', onclick: () => onConfigureApi(V.harness, el) }, '配置 API 密钥 ›') : null);
      return;
    }
    const refreshBtn = onRefreshModels ? h('button.ngo-btn.mp-api-btn', { type: 'button', onclick: async () => {
      refreshBtn.disabled = true;
      try {
        const nextAds = await onRefreshModels(V.harness);
        if (nextAds && typeof nextAds === 'object') { ads = nextAds; paint(); }
      } finally { if (refreshBtn.isConnected) refreshBtn.disabled = false; }
    } }, '刷新模型') : null;
    const srcText = auth.masked_key || (auth.source === 'env' ? '环境变量' : '本地');
    fill(apiBarEl,
      h('span.mp-api-msg', `API 已就绪（${srcText}）`),
      refreshBtn,
      onConfigureApi ? h('button.ngo-btn.mp-api-btn', { type: 'button', onclick: () => onConfigureApi(V.harness, el) }, '密钥设置') : null);
  }
  function paint() { paintVendors(); paintApiBar(); paintModels(); paintEfforts(); }

  searchIn.addEventListener('input', paintModels);
  searchIn.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' || e.isComposing || e.keyCode === 229) return;
    const q = searchIn.value.trim();
    if (!q) return;
    e.preventDefault();
    const exact = catalogOf(adOf()).some((m) => matchesModelId(m, q));
    if (!exact && listEl.querySelector('.mp-model:not(.mp-custom-opt)')) return;
    V.model = q;
    settleEffort(exact);
    paint(); emit();
  });
  paint();
  return {
    el,
    get value() { return { ...V }; },
    set(v = {}) { Object.assign(V, { harness: v.harness ?? V.harness, model: v.model ?? V.model, effort: v.effort ?? V.effort }); paint(); },
    setAdapters(nextAds = {}) { ads = nextAds || {}; paint(); },
  };
}

const modelPopup = anchoredPopup();

/** The picker in a small floating box under `anchor`, with 应用 / 取消. onApply(value) may return a promise. */
export function openModelPickerPopover(anchor, { adapters, quotas = null, harness, model, effort, title = '切换模型', onApply, onConfigureApi = null, onRefreshModels = null } = {}) {
  if (modelPopup.toggleClose(anchor)) return;
  let picker;
  picker = createModelPicker({
    adapters, quotas, harness, model, effort,
    onConfigureApi: onConfigureApi ? (pid) => onConfigureApi(pid, anchor) : null,
    onRefreshModels: onRefreshModels ? async (pid) => {
      const next = await onRefreshModels(pid);
      if (next) picker.setAdapters(next);
      return next;
    } : null,
  });
  const applyBtn = h('button.ngo-btn.primary.mp-apply', { type: 'button' }, '应用');
  const cancelBtn = h('button.ngo-btn', { type: 'button' }, '取消');
  const pop = h('div.mp-pop.ngo-box.ngo-pop', { role: 'dialog' }, h('div.mp-pop-h', title), picker.el, h('div.mp-pop-btns', cancelBtn, applyBtn));
  document.body.append(pop);
  const r = anchor.getBoundingClientRect();
  const W = pop.offsetWidth, H = pop.offsetHeight;
  pop.style.left = clamp(r.left, 6, window.innerWidth - W - 6) + 'px';
  pop.style.top = (r.bottom + H + 8 > window.innerHeight ? Math.max(40, r.top - H - 6) : r.bottom + 6) + 'px';
  anchor?.classList.add('active');
  const close = modelPopup.track(anchor, pop);
  cancelBtn.onclick = close;
  applyBtn.onclick = async () => {
    applyBtn.disabled = true;
    try { const r = await onApply?.(picker.value); if (r !== false) close(); } finally { applyBtn.disabled = false; }
  };
  return { el: pop, picker, close };
}
