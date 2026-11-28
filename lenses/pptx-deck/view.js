/* pptx-deck lens: thumbnails + slide canvas + notes, slide/shape diff against prev, click/box annotations. */
(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const V = {
    deck: null, url: null, diff: null, cur: 0, first: true, fit: 'fit', notes: true, showDiff: true,
    nav: [], navIdx: -1, scale: 1, prevCache: null, name: '',
  };

  // ------------------------------------------------------------------ signatures & diff
  const r1 = (v) => Math.round(v || 0);
  function shapeSig(s) {
    const x = s.xfrm || {};
    return JSON.stringify([s.kind, s.text || '', r1(x.x), r1(x.y), r1(x.w), r1(x.h), r1(x.rot), s.fill && (s.fill.color || s.fill.type), s.line && s.line.color, s.geom && s.geom.prst,
      s.imgHash || '', s.children ? s.children.map(shapeSig) : 0,
      s.tx ? s.tx.paras.map((p) => p.runs.map((r) => [r.rp.sz, r.rp.b, r.rp.i, r.rp.color].join(',')).join(';')).join('|') : '']);
  }
  function shapeKeys(shapes) {
    const seen = {};
    return shapes.map((s) => {
      const k = `${s.name}|${s.ph ? s.ph.type + ':' + (s.ph.idx || '') : ''}|${s.kind}`;
      seen[k] = (seen[k] || 0) + 1;
      return k + '#' + seen[k];
    });
  }
  const slideSig = (sl) => JSON.stringify([sl.bg && (sl.bg.color || sl.bg.type), sl.shapes.map(shapeSig), sl.notes]);
  const slideLoose = (sl) => sl.title || '';

  function lcs(a, b) {
    const n = a.length, m = b.length;
    const T = Array.from({ length: n + 1 }, () => new Int32Array(m + 1));
    for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) T[i][j] = a[i] === b[j] ? T[i + 1][j + 1] + 1 : Math.max(T[i + 1][j], T[i][j + 1]);
    const pairs = [];
    let i = 0, j = 0;
    while (i < n && j < m) {
      if (a[i] === b[j]) { pairs.push([i, j]); i++; j++; } else if (T[i + 1][j] >= T[i][j + 1]) i++; else j++;
    }
    return pairs;
  }

  function diffDecks(oldD, newD) {
    const A = oldD.slides.map(slideSig), B = newD.slides.map(slideSig);
    const same = lcs(A, B);
    const res = { slides: newD.slides.map(() => ({ state: 'same', prev: null, shapes: {}, removedShapes: [] })), removedSlides: [], counts: { added: 0, changed: 0, removed: 0 } };
    const anchors = [[-1, -1], ...same, [A.length, B.length]];
    for (let k = 0; k < anchors.length - 1; k++) {
      const [ai, bi] = anchors[k], [aj, bj] = anchors[k + 1];
      if (k > 0) res.slides[bi].prev = ai;
      const olds = []; for (let i = ai + 1; i < aj; i++) olds.push(i);
      const news = []; for (let j = bi + 1; j < bj; j++) news.push(j);
      // pair leftovers: same title first, then in order
      const pairs = [];
      const freeOld = olds.slice();
      for (const j of news) {
        const t = slideLoose(newD.slides[j]);
        const hit = freeOld.findIndex((i) => t && slideLoose(oldD.slides[i]) === t);
        if (hit >= 0) { pairs.push([freeOld[hit], j]); freeOld.splice(hit, 1); }
      }
      for (const j of news) {
        if (pairs.some((p) => p[1] === j)) continue;
        if (freeOld.length && news.length - pairs.length <= freeOld.length + 0) { pairs.push([freeOld.shift(), j]); }
      }
      for (const j of news) {
        const p = pairs.find((q) => q[1] === j);
        if (!p) { res.slides[j].state = 'added'; res.counts.added++; continue; }
        res.slides[j].state = 'changed'; res.slides[j].prev = p[0];
        shapeDiff(oldD.slides[p[0]], newD.slides[j], res.slides[j], res.counts);
      }
      for (const i of freeOld) { res.removedSlides.push({ index: i, title: oldD.slides[i].title || `第 ${i + 1} 页`, before: bj }); res.counts.removed++; }
    }
    return res;
  }
  function shapeDiff(os, ns, out, counts) {
    const ok = shapeKeys(os.shapes), nk = shapeKeys(ns.shapes);
    const om = new Map(ok.map((k, i) => [k, os.shapes[i]]));
    let any = false;
    nk.forEach((k, i) => {
      const o = om.get(k);
      if (!o) { out.shapes[i + 1] = 'added'; counts.added++; any = true; } else {
        om.delete(k);
        if (shapeSig(o) !== shapeSig(ns.shapes[i])) { out.shapes[i + 1] = 'changed'; counts.changed++; any = true; }
      }
    });
    for (const o of om.values()) { out.removedShapes.push(o.name || o.kind); counts.removed++; any = true; }
    if (!any) { counts.changed++; out.slideOnly = os.notes !== ns.notes ? '备注' : '背景/版式'; }
  }

  // ------------------------------------------------------------------ rendering
  function setMsg(t) { const m = $('msg'); m.textContent = t || ''; m.hidden = !t; }

  function renderRail() {
    const rail = $('rail');
    rail.innerHTML = '';
    const d = V.deck;
    const TW = 140;
    const s = TW / d.w;
    const ghostsBefore = {};
    if (V.diff) for (const g of V.diff.removedSlides) (ghostsBefore[g.before] = ghostsBefore[g.before] || []).push(g);
    const pinCount = countPins();
    const addGhosts = (j) => (ghostsBefore[j] || []).forEach((g) => {
      const e = document.createElement('div');
      e.className = 'pd-ghost';
      e.textContent = `－ 已删除：${g.title}`;
      e.title = `上一版本的第 ${g.index + 1} 页已删除`;
      rail.appendChild(e);
    });
    d.slides.forEach((sl, i) => {
      addGhosts(i);
      const t = document.createElement('div');
      t.className = 'pd-thumb' + (sl.hidden ? ' hid' : '');
      t.dataset.i = i;
      const no = document.createElement('div'); no.className = 'no'; no.textContent = i + 1;
      const fr = document.createElement('div'); fr.className = 'fr';
      fr.style.width = TW + 'px'; fr.style.height = (d.h * s).toFixed(1) + 'px';
      const el = PPTXRender.slide(sl, d);
      el.style.transform = `scale(${s})`;
      el.style.setProperty('--inv', String(1 / s));
      fr.appendChild(el);
      t.appendChild(no); t.appendChild(fr);
      const ds = V.diff && V.diff.slides[i];
      if (ds && ds.state !== 'same') {
        t.classList.add(ds.state === 'added' ? 'd-add' : 'd-chg');
        const tag = document.createElement('span');
        tag.className = 'pd-tag ' + (ds.state === 'added' ? 'add' : 'chg');
        tag.textContent = ds.state === 'added' ? '新' : '改';
        tag.title = ds.state === 'added' ? '本步新增的幻灯片' : '本步有改动的幻灯片';
        fr.appendChild(tag);
        markShapes(el, ds);
      }
      if (pinCount[i]) { const p = document.createElement('span'); p.className = 'pd-pincount'; p.textContent = '📍' + pinCount[i]; t.appendChild(p); }
      t.addEventListener('click', () => go(i));
      rail.appendChild(t);
    });
    addGhosts(d.slides.length);
    requestAnimationFrame(() => rail.querySelectorAll('.pd-slide').forEach((el) => PPTXRender.autofit(el)));
  }

  function markShapes(el, ds) {
    for (const k in ds.shapes) {
      const se = el.querySelector(`:scope > .pd-shape[data-shape="${k}"]`);
      if (!se) continue;
      se.classList.add(ds.shapes[k] === 'added' ? 'pd-d-add' : 'pd-d-chg');
      // tiny shapes (arrows, connectors) get the outline only — their labels would pile up on neighbours
      const w = parseFloat(se.style.width), hh = parseFloat(se.style.height);
      if (w < 90 || hh < 30) se.classList.add('pd-d-small');
    }
  }

  function renderMain() {
    const d = V.deck;
    const canvas = $('canvas');
    canvas.querySelectorAll(':scope > .pd-slide').forEach((e) => e.remove());
    const sl = d.slides[V.cur];
    if (!sl) return;
    const el = PPTXRender.slide(sl, d, { main: true });
    el.id = 'slide';
    canvas.insertBefore(el, $('overlay'));
    const ds = V.diff && V.diff.slides[V.cur];
    if (ds && ds.state === 'changed') markShapes(el, ds);
    fit();
    PPTXRender.autofit(el);
    $('notes-t').textContent = sl.notes || '';
    const rm = $('removed');
    rm.className = 'pd-removed';
    if (ds && ds.state === 'added') { rm.hidden = false; rm.classList.add('add'); rm.textContent = '＋ 本步新增的幻灯片'; }
    else if (ds && ds.removedShapes && ds.removedShapes.length) {
      rm.hidden = false;
      rm.textContent = `－ 本页删除 ${ds.removedShapes.length} 个形状：${ds.removedShapes.join('、')}`;
    } else if (ds && ds.slideOnly) { rm.hidden = false; rm.classList.add('chg'); rm.textContent = `～ 本页${ds.slideOnly}有改动`; }
    else rm.hidden = true;
    $('pg').textContent = `${V.cur + 1} / ${d.slides.length}`;
    $('pg-prev').disabled = V.cur <= 0;
    $('pg-next').disabled = V.cur >= d.slides.length - 1;
    document.querySelectorAll('.pd-thumb').forEach((t) => t.classList.toggle('cur', +t.dataset.i === V.cur));
    const ct = document.querySelector('.pd-thumb.cur');
    if (ct) ct.scrollIntoView({ block: 'nearest' });
    drawPins();
  }

  function fit() {
    const d = V.deck; if (!d) return;
    const main = $('main'), canvas = $('canvas'), el = $('slide');
    const W = main.clientWidth, H = main.clientHeight;
    const pad = 28;
    let s = V.fit === 'fit' ? Math.max(0.05, Math.min((W - pad * 2) / d.w, (H - pad * 2) / d.h)) : 1;
    V.scale = s;
    const cw = d.w * s, ch = d.h * s;
    canvas.style.width = cw + 'px'; canvas.style.height = ch + 'px';
    canvas.style.left = Math.max(pad, (W - cw) / 2) + 'px';
    canvas.style.top = Math.max(pad, (H - ch) / 2) + 'px';
    canvas.style.marginRight = canvas.style.marginBottom = pad + 'px';
    main.classList.toggle('scroll', V.fit !== 'fit');
    if (el) { el.style.transform = `scale(${s})`; el.style.setProperty('--inv', String(1 / s)); }
    $('zoom').textContent = Math.round(s * 100) + '%';
    drawPins();
  }

  // ------------------------------------------------------------------ annotations
  function annSlide(a) {
    if (a.anchor && Number.isFinite(+a.anchor.slide)) return +a.anchor.slide - 1;
    const m = /^slide\[(\d+)\]/.exec(a.locator || '');
    return m ? +m[1] - 1 : -1;
  }
  function countPins() {
    const c = {};
    for (const a of HBLens.annotations || []) { const i = annSlide(a); if (i >= 0) c[i] = (c[i] || 0) + 1; }
    return c;
  }
  function annPoint(a) {
    const an = a.anchor || {};
    if (Number.isFinite(+an.x) && Number.isFinite(+an.y)) return [+an.x, +an.y];
    if (an.rect) return [an.rect[0], an.rect[1]];
    const m = /shape\[(\d+)\]/.exec(a.locator || '');
    const sh = m && V.deck.slides[annSlide(a)] && V.deck.slides[annSlide(a)].shapes[+m[1] - 1];
    if (sh && sh.xfrm) return [(sh.xfrm.x + sh.xfrm.w / 2) / V.deck.w, (sh.xfrm.y + sh.xfrm.h / 2) / V.deck.h];
    const xy = /@xy:([\d.]+),([\d.]+)/.exec(a.locator || '');
    if (xy) return [+xy[1], +xy[2]];
    return null;
  }
  function drawPins() {
    const ov = $('overlay');
    ov.querySelectorAll('.hb-pin, .pd-annrect').forEach((p) => p.remove());
    if (!V.deck) return;
    const cw = V.deck.w * V.scale, ch = V.deck.h * V.scale;
    (HBLens.annotations || []).forEach((a, n) => {
      if (annSlide(a) !== V.cur) return;
      const an = a.anchor || {};
      if (an.rect) {
        const r = document.createElement('div');
        r.className = 'pd-annrect';
        Object.assign(r.style, { left: an.rect[0] * cw + 'px', top: an.rect[1] * ch + 'px', width: (an.rect[2] - an.rect[0]) * cw + 'px', height: (an.rect[3] - an.rect[1]) * ch + 'px' });
        ov.appendChild(r);
      }
      const pt = annPoint(a);
      if (!pt) return;
      const p = document.createElement('div');
      p.className = 'hb-pin';
      p.dataset.state = a.state || 'open';
      p.dataset.id = a.id || '';
      p.title = `${a.locator}${a.note ? '\n' + a.note : ''}`;
      p.innerHTML = `<span>${n + 1}</span>`;
      p.style.left = pt[0] * cw + 'px'; p.style.top = pt[1] * ch + 'px';
      p.addEventListener('pointerdown', (e) => e.stopPropagation());
      p.addEventListener('click', (e) => { e.stopPropagation(); flash(p); });
      ov.appendChild(p);
    });
  }
  function flash(el) { if (!el) return; el.classList.remove('hb-flash'); void el.offsetWidth; el.classList.add('hb-flash'); }

  // ------------------------------------------------------------------ navigation
  function go(i, keepNav) {
    if (!V.deck) return;
    i = Math.max(0, Math.min(V.deck.slides.length - 1, i));
    V.cur = i;
    renderMain();
    if (!keepNav) V.navIdx = -1;
    HBLens.setState({ slide: V.cur, fit: V.fit, notes: V.notes, showDiff: V.showDiff });
  }
  function buildNav() {
    V.nav = [];
    if (!V.diff) return;
    V.diff.slides.forEach((ds, i) => {
      if (ds.state === 'added') V.nav.push({ slide: i, shape: null });
      else if (ds.state === 'changed') {
        const ks = Object.keys(ds.shapes).map(Number).sort((a, b) => a - b);
        if (!ks.length) V.nav.push({ slide: i, shape: null });
        for (const k of ks) V.nav.push({ slide: i, shape: k });
      }
    });
    V.navIdx = -1;
  }
  function stepNav(dir) {
    const N = V.nav.length;
    if (!N) return;
    let k;
    if (V.navIdx >= 0 && V.nav[V.navIdx] && V.nav[V.navIdx].slide === V.cur) k = V.navIdx + dir;
    else if (dir > 0) { k = V.nav.findIndex((n) => n.slide >= V.cur); if (k < 0) k = 0; }
    else { k = -1; V.nav.forEach((n, i) => { if (n.slide <= V.cur) k = i; }); }
    k = (k + N) % N;
    V.navIdx = k;
    const n = V.nav[k];
    go(n.slide, true);
    if (n.shape) flash(document.querySelector(`#slide > .pd-shape[data-shape="${n.shape}"]`));
    updateChrome();
  }
  function updateChrome() {
    const c = V.diff ? V.diff.counts : null;
    const chg = $('chg');
    if (!c) chg.innerHTML = '<span class="lt-muted">无上一版本</span>';
    else if (!c.added && !c.changed && !c.removed) chg.innerHTML = '<span class="lt-muted">与上一版本相同</span>';
    else chg.innerHTML = `<span class="a" title="新增（幻灯片/形状）">＋${c.added}</span><span class="c" title="修改的形状">～${c.changed}</span><span class="r" title="删除（幻灯片/形状）">－${c.removed}</span>`;
    $('chg-prev').disabled = $('chg-next').disabled = !V.nav.length;
    if (V.nav.length && V.navIdx >= 0) $('chg-next').title = `下一处变动（${V.navIdx + 1}/${V.nav.length}）`;
  }

  // ------------------------------------------------------------------ pointer
  let drag = null;
  function slidePoint(e) {
    const r = $('canvas').getBoundingClientRect();
    return [Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)), Math.max(0, Math.min(1, (e.clientY - r.top) / r.height))];
  }
  const f2 = (v) => v.toFixed(2);
  $('canvas').addEventListener('pointerdown', (e) => {
    if (e.button !== 0 || !V.deck) return;
    drag = { x: e.clientX, y: e.clientY, p: slidePoint(e), band: null, target: e.target };
    $('canvas').setPointerCapture(e.pointerId);
  });
  $('canvas').addEventListener('pointermove', (e) => {
    if (!drag || !HBLens.annotateMode) return;
    if (Math.hypot(e.clientX - drag.x, e.clientY - drag.y) < 5) return;
    if (!drag.band) { drag.band = document.createElement('div'); drag.band.className = 'pd-band'; $('overlay').appendChild(drag.band); }
    const q = slidePoint(e), cw = V.deck.w * V.scale, ch = V.deck.h * V.scale;
    const x0 = Math.min(drag.p[0], q[0]), y0 = Math.min(drag.p[1], q[1]), x1 = Math.max(drag.p[0], q[0]), y1 = Math.max(drag.p[1], q[1]);
    Object.assign(drag.band.style, { left: x0 * cw + 'px', top: y0 * ch + 'px', width: (x1 - x0) * cw + 'px', height: (y1 - y0) * ch + 'px' });
  });
  $('canvas').addEventListener('pointerup', (e) => {
    if (!drag) return;
    const d = drag; drag = null;
    if (d.band) {
      d.band.remove();
      const q = slidePoint(e);
      const rect = [Math.min(d.p[0], q[0]), Math.min(d.p[1], q[1]), Math.max(d.p[0], q[0]), Math.max(d.p[1], q[1])].map((v) => +v.toFixed(4));
      const sn = V.cur + 1;
      HBLens.annotate({ locator: `slide[${sn}]@rect:${rect.map(f2).join(',')}`, anchor: { slide: sn, rect, x: rect[0], y: rect[1] }, excerpt: shapesIn(rect) });
      return;
    }
    const [x, y] = slidePoint(e);
    const sn = V.cur + 1;
    const hit = document.elementFromPoint(e.clientX, e.clientY);
    const se = hit && hit.closest && hit.closest('#slide > .pd-shape[data-shape]');
    if (se) {
      const k = +se.dataset.shape;
      const sh = V.deck.slides[V.cur].shapes[k - 1];
      const excerpt = ((sh.text || '').replace(/\s+/g, ' ').trim().slice(0, 80)) || sh.name || sh.kind;
      HBLens.point({ locator: `slide[${sn}]/shape[${k}]`, anchor: { slide: sn, shape: k, name: sh.name, x: +x.toFixed(4), y: +y.toFixed(4) }, excerpt });
    } else {
      HBLens.point({ locator: `slide[${sn}]@xy:${f2(x)},${f2(y)}`, anchor: { slide: sn, shape: null, name: null, x: +x.toFixed(4), y: +y.toFixed(4) }, excerpt: V.deck.slides[V.cur].title || '' });
    }
  });
  function shapesIn(rect) {
    const d = V.deck, sl = d.slides[V.cur];
    const names = sl.shapes.filter((s) => s.xfrm && s.xfrm.x / d.w < rect[2] && (s.xfrm.x + s.xfrm.w) / d.w > rect[0] && s.xfrm.y / d.h < rect[3] && (s.xfrm.y + s.xfrm.h) / d.h > rect[1])
      .map((s) => (s.text || s.name || '').replace(/\s+/g, ' ').trim().slice(0, 30)).filter(Boolean);
    return names.join(' / ').slice(0, 120);
  }

  // ------------------------------------------------------------------ chrome wiring
  $('pg-prev').onclick = () => go(V.cur - 1);
  $('pg-next').onclick = () => go(V.cur + 1);
  $('chg-prev').onclick = () => stepNav(-1);
  $('chg-next').onclick = () => stepNav(1);
  $('chg-show').onclick = () => { V.showDiff = !V.showDiff; applyDiffVis(); HBLens.setState({ slide: V.cur, fit: V.fit, notes: V.notes, showDiff: V.showDiff }); };
  function applyDiffVis() { $('chg-show').classList.toggle('on', V.showDiff); document.body.classList.toggle('pd-nodiff', !V.showDiff); }
  const setFit = (f) => { V.fit = f; $('fit-fit').classList.toggle('on', f === 'fit'); $('fit-100').classList.toggle('on', f !== 'fit'); fit(); HBLens.setState({ slide: V.cur, fit: V.fit, notes: V.notes, showDiff: V.showDiff }); };
  $('fit-fit').onclick = () => setFit('fit');
  $('fit-100').onclick = () => setFit('100');
  const setNotes = (on) => { V.notes = on; $('notes').hidden = !on; $('notes-btn').classList.toggle('on', on); fit(); };
  $('notes-btn').onclick = () => { setNotes(!V.notes); HBLens.setState({ slide: V.cur, fit: V.fit, notes: V.notes, showDiff: V.showDiff }); };
  window.addEventListener('keydown', (e) => {
    if (!V.deck || e.target.closest('input, textarea')) return;
    if (['ArrowDown', 'PageDown', 'ArrowRight'].includes(e.key)) { go(V.cur + 1); e.preventDefault(); }
    else if (['ArrowUp', 'PageUp', 'ArrowLeft'].includes(e.key)) { go(V.cur - 1); e.preventDefault(); }
    else if (e.key === 'Home') go(0); else if (e.key === 'End') go(V.deck.slides.length - 1);
  });
  new ResizeObserver(() => fit()).observe($('main'));

  // ------------------------------------------------------------------ protocol
  HBLens.onLoad(async (msg) => {
    const t = msg.target || {};
    V.name = t.name || '';
    $('file').textContent = '📽️ ' + (t.name || '');
    $('file').title = t.path || t.url || '';
    $('step').textContent = msg.step && msg.step.n != null ? `第 ${msg.step.n} 步` : '';
    if (!V.deck) setMsg('正在解析 ' + (t.name || '') + ' …');
    let deck;
    try {
      deck = await PPTX.parse(await HBLens.fetchBytes(t.url), { images: true });
    } catch (e) {
      setMsg('无法解析该 PPTX：' + (e.message || e));
      throw e;
    }
    let diff = null;
    const prevUrl = msg.prev && msg.prev.url;
    let prevDeck = null;
    if (prevUrl) {
      try {
        if (V.prevCache && V.prevCache.url === prevUrl) prevDeck = V.prevCache.deck;
        else if (V.deck && V.url === prevUrl) prevDeck = V.deck;
        else prevDeck = await PPTX.parse(await HBLens.fetchBytes(prevUrl), { images: false });
        diff = diffDecks(prevDeck, deck);
      } catch (e) { console.warn('[pptx-deck] prev version unreadable:', e); deck.warnings.push('上一版本无法解析，未显示差异'); }
    }
    // choose the slide to show
    let cur = V.cur;
    const st = msg.state || {};
    if (V.first) {
      cur = Number.isFinite(+st.slide) ? +st.slide : 0;
      if (st.fit) V.fit = st.fit;
      if (st.notes === false) V.notes = false;
      if (st.showDiff === false) V.showDiff = false;
    } else if (diff && prevDeck === V.deck) {
      // follow the same slide across inserted/removed slides
      const m = diff.slides.findIndex((s) => s.prev === V.cur);
      if (m >= 0) cur = m;
    }
    const old = V.deck;
    V.deck = deck; V.url = t.url; V.diff = diff;
    V.prevCache = prevDeck ? { url: prevUrl, deck: prevDeck } : null;
    V.cur = Math.max(0, Math.min(deck.slides.length - 1, cur));
    V.first = false;
    setNotes(V.notes);
    $('fit-fit').classList.toggle('on', V.fit === 'fit'); $('fit-100').classList.toggle('on', V.fit !== 'fit');
    applyDiffVis();
    buildNav();
    if (!deck.slides.length) setMsg('该演示文稿没有幻灯片'); else setMsg('');
    renderRail();
    renderMain();
    updateChrome();
    if (old && old !== prevDeck) old.revoke();
    else if (old) setTimeout(() => old.revoke(), 0);
    HBLens.setState({ slide: V.cur, fit: V.fit, notes: V.notes, showDiff: V.showDiff });
    await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
    const shapes = deck.slides.reduce((n, s) => n + s.shapes.length, 0);
    return {
      slides: deck.slides.length, shapes, slide: V.cur + 1, size: [Math.round(deck.w), Math.round(deck.h)],
      changes: diff ? Object.assign({}, diff.counts) : { added: 0, changed: 0, removed: 0 },
      changedSlides: diff ? diff.slides.map((s, i) => (s.state !== 'same' ? `${i + 1}:${s.state}` : null)).filter(Boolean) : [],
      removedSlides: diff ? diff.removedSlides.map((g) => g.title) : [],
      warnings: deck.warnings,
    };
  });
  HBLens.onAnnotations(() => { drawPins(); if (V.deck) updatePinCounts(); });
  function updatePinCounts() {
    const c = countPins();
    document.querySelectorAll('.pd-thumb').forEach((t) => {
      let p = t.querySelector('.pd-pincount');
      const n = c[+t.dataset.i];
      if (!n) { if (p) p.remove(); return; }
      if (!p) { p = document.createElement('span'); p.className = 'pd-pincount'; t.appendChild(p); }
      p.textContent = '📍' + n;
    });
  }
  HBLens.onMode(() => {});
  HBLens.onFocus((m) => {
    if (!V.deck) return;
    const a = { locator: m.locator, anchor: m.anchor };
    const i = annSlide(a);
    if (i >= 0 && i !== V.cur) go(i);
    const sm = /shape\[(\d+)\]/.exec(m.locator || '');
    const k = (m.anchor && m.anchor.shape) || (sm && +sm[1]);
    if (k) flash(document.querySelector(`#slide > .pd-shape[data-shape="${k}"]`));
    const idx = (HBLens.annotations || []).findIndex((x) => x.locator === m.locator);
    const pins = $('overlay').querySelectorAll('.hb-pin');
    const pin = Array.from(pins).find((p) => p.querySelector('span').textContent === String(idx + 1));
    flash(pin);
  });
})();
