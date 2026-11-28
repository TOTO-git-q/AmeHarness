/* pptx-deck: pure DOM renderer for the model produced by pptx.js.
 * PPTXRender.slide(slide, deck, {main}) -> HTMLElement (.pd-slide, W x H px, true slide colours).
 * Top-level slide shapes carry data-shape="<1-based spTree index>" for hit-testing and diff marks.
 * PPTXRender.autofit(root) shrinks text in normAutofit bodies that overflow (python-pptx never stores fontScale). */
(function () {
  'use strict';
  const PT = 96 / 72;
  let uid = 0;
  const h = (tag, cls, style) => { const e = document.createElement(tag); if (cls) e.className = cls; if (style) Object.assign(e.style, style); return e; };
  const SVGNS = 'http://www.w3.org/2000/svg';
  const sv = (tag, attrs) => { const e = document.createElementNS(SVGNS, tag); for (const k in attrs || {}) if (attrs[k] != null) e.setAttribute(k, attrs[k]); return e; };
  const px = (v) => `${+(+v).toFixed(2)}px`;

  // ------------------------------------------------------------------ preset geometry (subset), path in shape px
  function geomPath(g, w, h) {
    const ss = Math.min(w, h);
    const av = (g && g.av) || {};
    const A = (k, d) => (av[k] != null ? av[k] : d) / 100000;
    const P = (pts) => 'M' + pts.map((p) => p.map((v) => +v.toFixed(2)).join(' ')).join(' L') + ' Z';
    const prst = (g && g.prst) || 'rect';
    switch (prst) {
      case 'rect': case 'flowChartProcess': case 'textBox': return { d: P([[0, 0], [w, 0], [w, h], [0, h]]) };
      case 'roundRect': case 'flowChartAlternateProcess': {
        const r = Math.min(ss * A('adj', 16667), w / 2, h / 2);
        return { d: `M${r} 0 H${w - r} A${r} ${r} 0 0 1 ${w} ${r} V${h - r} A${r} ${r} 0 0 1 ${w - r} ${h} H${r} A${r} ${r} 0 0 1 0 ${h - r} V${r} A${r} ${r} 0 0 1 ${r} 0 Z` };
      }
      case 'flowChartTerminator': { const r = Math.min(w, h) / 2; return { d: `M${r} 0 H${w - r} A${r} ${r} 0 0 1 ${w - r} ${h} H${r} A${r} ${r} 0 0 1 ${r} 0 Z` }; }
      case 'round2SameRect': { const r = Math.min(ss * A('adj1', 16667), w / 2, h / 2); return { d: `M${r} 0 H${w - r} A${r} ${r} 0 0 1 ${w} ${r} V${h} H0 V${r} A${r} ${r} 0 0 1 ${r} 0 Z` }; }
      case 'snip1Rect': { const s = ss * A('adj', 16667); return { d: P([[0, 0], [w - s, 0], [w, s], [w, h], [0, h]]) }; }
      case 'ellipse': case 'flowChartConnector': case 'cloud': case 'heart':
        return { d: `M0 ${h / 2} A${w / 2} ${h / 2} 0 1 1 ${w} ${h / 2} A${w / 2} ${h / 2} 0 1 1 0 ${h / 2} Z` };
      case 'donut': { const t = ss * A('adj', 25000); return { d: `M0 ${h / 2} A${w / 2} ${h / 2} 0 1 1 ${w} ${h / 2} A${w / 2} ${h / 2} 0 1 1 0 ${h / 2} Z M${t} ${h / 2} A${w / 2 - t} ${h / 2 - t} 0 1 0 ${w - t} ${h / 2} A${w / 2 - t} ${h / 2 - t} 0 1 0 ${t} ${h / 2} Z`, evenodd: true }; }
      case 'triangle': case 'flowChartExtract': { const x = w * A('adj', 50000); return { d: P([[x, 0], [w, h], [0, h]]) }; }
      case 'rtTriangle': return { d: P([[0, 0], [w, h], [0, h]]) };
      case 'diamond': case 'flowChartDecision': return { d: P([[w / 2, 0], [w, h / 2], [w / 2, h], [0, h / 2]]) };
      case 'parallelogram': case 'flowChartInputOutput': { const o = Math.min(ss * A('adj', 25000), w); return { d: P([[o, 0], [w, 0], [w - o, h], [0, h]]) }; }
      case 'trapezoid': { const o = Math.min(ss * A('adj', 25000), w / 2); return { d: P([[o, 0], [w - o, 0], [w, h], [0, h]]) }; }
      case 'pentagon': case 'homePlate': { const o = Math.min(ss * A('adj', 50000), w); return { d: P([[0, 0], [w - o, 0], [w, h / 2], [w - o, h], [0, h]]) }; }
      case 'chevron': { const o = Math.min(ss * A('adj', 50000), w); return { d: P([[0, 0], [w - o, 0], [w, h / 2], [w - o, h], [0, h], [o, h / 2]]) }; }
      case 'hexagon': { const o = Math.min(ss * A('adj', 25000), w / 2); return { d: P([[o, 0], [w - o, 0], [w, h / 2], [w - o, h], [o, h], [0, h / 2]]) }; }
      case 'octagon': { const o = ss * A('adj', 29289); return { d: P([[o, 0], [w - o, 0], [w, o], [w, h - o], [w - o, h], [o, h], [0, h - o], [0, o]]) }; }
      case 'plus': { const o = ss * A('adj', 25000); return { d: P([[o, 0], [w - o, 0], [w - o, o], [w, o], [w, h - o], [w - o, h - o], [w - o, h], [o, h], [o, h - o], [0, h - o], [0, o], [o, o]]) }; }
      case 'rightArrow': case 'leftArrow': case 'upArrow': case 'downArrow': {
        const vert = prst === 'upArrow' || prst === 'downArrow';
        const L = vert ? h : w, T = vert ? w : h;
        const shaft = T * A('adj1', 50000), head = Math.min(Math.min(w, h) * A('adj2', 50000), L);
        let pts = [[0, (T - shaft) / 2], [L - head, (T - shaft) / 2], [L - head, 0], [L, T / 2], [L - head, T], [L - head, (T + shaft) / 2], [0, (T + shaft) / 2]];
        if (prst === 'leftArrow') pts = pts.map(([x, y]) => [L - x, y]);
        if (prst === 'downArrow') pts = pts.map(([x, y]) => [y, x]);
        if (prst === 'upArrow') pts = pts.map(([x, y]) => [y, L - x]);
        return { d: P(pts) };
      }
      case 'leftRightArrow': { const shaft = h * A('adj1', 50000), head = Math.min(ss * A('adj2', 50000), w / 2); return { d: P([[0, h / 2], [head, 0], [head, (h - shaft) / 2], [w - head, (h - shaft) / 2], [w - head, 0], [w, h / 2], [w - head, h], [w - head, (h + shaft) / 2], [head, (h + shaft) / 2], [head, h]]) }; }
      case 'star5': {
        const pts = []; for (let i = 0; i < 10; i++) { const a = -Math.PI / 2 + (i * Math.PI) / 5; const r = i % 2 ? 0.38 : 0.5; pts.push([w / 2 + Math.cos(a) * w * r, h / 2 + Math.sin(a) * h * r * 1.05 + h * 0.03]); }
        return { d: P(pts) };
      }
      case 'can': { const ry = Math.min(ss * A('adj', 25000), h / 2) / 2; return { d: `M0 ${ry} A${w / 2} ${ry} 0 0 1 ${w} ${ry} V${h - ry} A${w / 2} ${ry} 0 0 1 0 ${h - ry} Z M0 ${ry} A${w / 2} ${ry} 0 0 0 ${w} ${ry}` }; }
      case 'frame': { const t = ss * A('adj1', 12500); return { d: `${P([[0, 0], [w, 0], [w, h], [0, h]])} ${P([[t, t], [t, h - t], [w - t, h - t], [w - t, t]])}`, evenodd: true }; }
      case 'line': case 'straightConnector1': case 'bentConnector2': case 'bentConnector3': case 'bentConnector4': case 'curvedConnector2': case 'curvedConnector3': case 'curvedConnector4':
        if (prst === 'bentConnector3') { const x = w * A('adj1', 50000); return { d: `M0 0 H${x} V${h} H${w}`, open: true }; }
        if (prst === 'curvedConnector3') return { d: `M0 0 C${w / 2} 0 ${w / 2} ${h} ${w} ${h}`, open: true };
        return { d: `M0 0 L${w} ${h}`, open: true };
      default: return { d: P([[0, 0], [w, 0], [w, h], [0, h]]), unknown: prst };
    }
  }

  function custPath(paths, w, h) {
    let d = '';
    let open = true;
    for (const p of paths) {
      const sx = p.w ? w / p.w : 1, sy = p.h ? h / p.h : 1;
      let cx = 0, cy = 0;
      for (const c of p.cmds) {
        const pts = c.pts.map(([x, y]) => [x * sx, y * sy]);
        if (c.op === 'moveTo') { [cx, cy] = pts[0]; d += `M${cx.toFixed(2)} ${cy.toFixed(2)} `; }
        else if (c.op === 'lnTo') { [cx, cy] = pts[0]; d += `L${cx.toFixed(2)} ${cy.toFixed(2)} `; }
        else if (c.op === 'cubicBezTo') { d += `C${pts.map((q) => q.map((v) => v.toFixed(2)).join(' ')).join(' ')} `; [cx, cy] = pts[2]; }
        else if (c.op === 'quadBezTo') { d += `Q${pts.map((q) => q.map((v) => v.toFixed(2)).join(' ')).join(' ')} `; [cx, cy] = pts[1]; }
        else if (c.op === 'arcTo') {
          const a = c.arc; const wr = a.wR / 9525 * 1, hr = a.hR / 9525 * 1;
          const st = a.st * Math.PI / 180, sw = a.sw * Math.PI / 180;
          const ox = cx - wr * Math.cos(st), oy = cy - hr * Math.sin(st);
          const ex = ox + wr * Math.cos(st + sw), ey = oy + hr * Math.sin(st + sw);
          d += `A${wr.toFixed(2)} ${hr.toFixed(2)} 0 ${Math.abs(a.sw) > 180 ? 1 : 0} ${sw > 0 ? 1 : 0} ${ex.toFixed(2)} ${ey.toFixed(2)} `;
          cx = ex; cy = ey;
        } else if (c.op === 'close') { d += 'Z '; open = false; }
      }
    }
    return { d, open };
  }

  function gradDef(defs, fill, id) {
    let g;
    if (fill.radial) g = sv('radialGradient', { id, cx: '50%', cy: '50%', r: '70%' });
    else {
      const a = (fill.angle || 0) * Math.PI / 180;
      const dx = Math.cos(a) / 2, dy = Math.sin(a) / 2;
      g = sv('linearGradient', { id, x1: 0.5 - dx, y1: 0.5 - dy, x2: 0.5 + dx, y2: 0.5 + dy });
    }
    for (const s of fill.stops) g.appendChild(sv('stop', { offset: `${s.pos}%`, 'stop-color': s.color }));
    defs.appendChild(g);
  }
  function cssFill(fill) {
    if (!fill || fill.type === 'none' || fill.type === 'grp') return 'transparent';
    if (fill.type === 'solid') return fill.color;
    if (fill.type === 'grad') {
      const stops = fill.stops.map((s) => `${s.color} ${s.pos}%`).join(', ');
      return fill.radial ? `radial-gradient(circle, ${stops})` : `linear-gradient(${(fill.angle || 0) + 90}deg, ${stops})`;
    }
    if (fill.type === 'img') return fill.url ? `center / cover no-repeat url("${fill.url}")` : '#ddd';
    return 'transparent';
  }
  const DASH = { dash: '4 3', sysDash: '3 1', dot: '1 2', sysDot: '1 1', lgDash: '8 3', dashDot: '4 3 1 3', lgDashDot: '8 3 1 3', sysDashDot: '3 1 1 1' };

  // ------------------------------------------------------------------ text
  function fontFamily(rp) {
    const fam = [rp.font, rp.eaFont, 'Microsoft YaHei', 'Segoe UI', 'sans-serif'].filter(Boolean);
    return fam.map((f) => (/^[a-z-]+$/i.test(f) && ['sans-serif', 'serif', 'monospace'].includes(f) ? f : `"${f.replace(/"/g, '')}"`)).join(', ');
  }
  function runSpan(r) {
    const rp = r.rp;
    const s = h('span');
    const size = rp.sz * PT * (rp.baseline ? 0.7 : 1);
    s.style.fontSize = `calc(var(--fs, 1) * ${size.toFixed(2)}px)`;
    s.style.fontFamily = fontFamily(rp);
    if (rp.b) s.style.fontWeight = '700';
    if (rp.i) s.style.fontStyle = 'italic';
    const deco = [rp.u && 'underline', rp.strike && 'line-through'].filter(Boolean).join(' ');
    if (deco) s.style.textDecoration = deco;
    if (rp.color) s.style.color = rp.color;
    if (rp.hl) s.style.background = rp.hl;
    if (rp.baseline) s.style.verticalAlign = rp.baseline > 0 ? 'super' : 'sub';
    if (rp.cap === 'all') s.style.textTransform = 'uppercase';
    if (rp.cap === 'small') s.style.fontVariant = 'small-caps';
    if (rp.spc) s.style.letterSpacing = px(rp.spc * PT);
    s.textContent = r.text;
    return s;
  }
  function paraEls(tx, scaleLn) {
    const out = [];
    for (const p of tx.paras) {
      const d = h('div', 'pd-p');
      const firstRp = (p.runs.find((r) => !r.br && r.text) || {}).rp || p.endRp;
      const fsz = firstRp.sz * PT;
      d.style.textAlign = { l: 'left', ctr: 'center', r: 'right', just: 'justify', dist: 'justify' }[p.algn] || 'left';
      d.style.paddingLeft = px(p.marL);
      d.style.textIndent = px(p.indent);
      const red = 1 - (scaleLn || 0);
      if (p.lnSpc && p.lnSpc.pct != null) d.style.lineHeight = (p.lnSpc.pct * 1.2 * red).toFixed(3);
      else if (p.lnSpc && p.lnSpc.pts != null) d.style.lineHeight = `calc(var(--fs, 1) * ${(p.lnSpc.pts * PT).toFixed(2)}px)`;
      else d.style.lineHeight = (1.2 * red).toFixed(3);
      const sp = (v) => (v ? (v.pct != null ? `calc(var(--fs, 1) * ${(v.pct * fsz).toFixed(2)}px)` : `calc(var(--fs, 1) * ${(v.pts * PT).toFixed(2)}px)`) : '0');
      d.style.marginTop = sp(p.spcBef);
      d.style.marginBottom = sp(p.spcAft);
      if (p.bullet) {
        const b = h('span', 'pd-bu');
        b.textContent = p.bullet.text;
        b.style.fontSize = `calc(var(--fs, 1) * ${(fsz * p.bullet.sz).toFixed(2)}px)`;
        b.style.color = p.bullet.color || firstRp.color;
        if (p.bullet.font && !/wingdings|symbol/i.test(p.bullet.font)) b.style.fontFamily = `"${p.bullet.font}", "Segoe UI Symbol", sans-serif`;
        if (p.indent < 0) { b.style.display = 'inline-block'; b.style.width = px(-p.indent); b.style.textIndent = '0'; }
        else b.style.marginRight = '0.5em';
        d.appendChild(b);
      }
      let any = false;
      for (const r of p.runs) {
        if (r.br) { d.appendChild(h('br')); continue; }
        if (!r.text) continue;
        d.appendChild(runSpan(r)); any = true;
      }
      if (!any) { const e = runSpan({ text: '​', rp: p.endRp }); d.appendChild(e); }
      out.push(d);
    }
    return out;
  }
  function textBox(tx, w, hgt) {
    const b = tx.body;
    const box = h('div', 'pd-tx');
    box.style.left = px(b.lIns); box.style.right = px(b.rIns); box.style.top = px(b.tIns); box.style.bottom = px(b.bIns);
    box.style.justifyContent = { t: 'flex-start', ctr: 'center', b: 'flex-end', just: 'center', dist: 'center' }[b.anchor] || 'flex-start';
    if (b.wrap === 'none') box.style.whiteSpace = 'pre';
    if (/vert/i.test(b.vert) && b.vert !== 'horz') { box.style.writingMode = 'vertical-rl'; if (b.vert === 'vert270') box.style.transform = 'rotate(180deg)'; }
    box.style.setProperty('--fs', String(b.fontScale || 1));
    if (b.autofit === 'norm') box.dataset.fit = '1';
    const inner = h('div', 'pd-txi');
    for (const p of paraEls(tx, b.lnRed)) inner.appendChild(p);
    box.appendChild(inner);
    return box;
  }

  // ------------------------------------------------------------------ shapes
  function geomSvg(s, w, hgt) {
    const fill = s.fill;
    const line = s.line;
    const isLine = s.kind === 'cxn' || (s.geom && /^(line|straightConnector1|bentConnector|curvedConnector)/.test(s.geom.prst || ''));
    const hasFill = !isLine && fill && fill.type !== 'none' && fill.type !== 'grp';
    const hasLine = line && line.color && line.color !== 'none';
    if (!hasFill && !hasLine) return null;
    const g = s.geom && s.geom.cust ? custPath(s.geom.cust, w, hgt) : geomPath(s.geom, w, hgt);
    const svg = sv('svg', { class: 'pd-geo', width: w, height: hgt, viewBox: `0 0 ${Math.max(w, 0.01)} ${Math.max(hgt, 0.01)}`, overflow: 'visible' });
    const defs = sv('defs');
    svg.appendChild(defs);
    const path = sv('path', { d: g.d });
    if (g.evenodd) path.setAttribute('fill-rule', 'evenodd');
    if (hasFill && !g.open) {
      if (fill.type === 'solid') path.setAttribute('fill', fill.color);
      else if (fill.type === 'grad') { const id = `pdg${++uid}`; gradDef(defs, fill, id); path.setAttribute('fill', `url(#${id})`); }
      else if (fill.type === 'img' && fill.url) {
        const id = `pdp${++uid}`;
        const pat = sv('pattern', { id, patternUnits: 'userSpaceOnUse', width: w, height: hgt });
        pat.appendChild(sv('image', { href: fill.url, width: w, height: hgt, preserveAspectRatio: 'xMidYMid slice' }));
        defs.appendChild(pat); path.setAttribute('fill', `url(#${id})`);
      } else path.setAttribute('fill', 'none');
    } else path.setAttribute('fill', 'none');
    if (hasLine) {
      path.setAttribute('stroke', line.color);
      path.setAttribute('stroke-width', line.w || 0.75 * PT);
      if (line.dash && DASH[line.dash]) path.setAttribute('stroke-dasharray', DASH[line.dash].split(' ').map((v) => v * (line.w || 1)).join(' '));
      for (const [end, key] of [['marker-start', 'head'], ['marker-end', 'tail']]) {
        if (!line[key]) continue;
        const id = `pdm${++uid}`;
        const m = sv('marker', { id, viewBox: '0 0 10 10', refX: 8, refY: 5, markerWidth: 4, markerHeight: 4, orient: 'auto-start-reverse' });
        m.appendChild(line[key] === 'oval' ? sv('circle', { cx: 5, cy: 5, r: 4, fill: line.color }) : sv('path', { d: 'M0 0 L10 5 L0 10 z', fill: line.color }));
        defs.appendChild(m);
        path.setAttribute(end, `url(#${id})`);
      }
    }
    svg.appendChild(path);
    if (s.geom && s.geom.prst === 'can' && hasFill) svg.appendChild(sv('path', { d: g.d.split(' M').slice(1).map((x) => 'M' + x).join(' '), fill: 'none', stroke: hasLine ? line.color : 'rgba(0,0,0,.25)' }));
    if (s.shadow) svg.style.filter = `drop-shadow(${px(s.shadow.dx)} ${px(s.shadow.dy)} ${px(s.shadow.blur / 2)} ${s.shadow.color})`;
    return svg;
  }

  function tableEl(t) {
    const tbl = h('table', 'pd-tbl');
    const cg = h('colgroup');
    let total = 0;
    for (const c of t.cols) { const col = h('col'); col.style.width = px(c); cg.appendChild(col); total += c; }
    tbl.appendChild(cg);
    tbl.style.width = px(total);
    for (const r of t.rows) {
      const tr = h('tr');
      tr.style.height = px(r.h);
      for (const c of r.cells) {
        if (c.hMerge || c.vMerge) continue;
        const td = h('td');
        if (c.span > 1) td.colSpan = c.span;
        if (c.rowSpan > 1) td.rowSpan = c.rowSpan;
        td.style.background = cssFill(c.fill);
        td.style.padding = `${px(c.mar.t)} ${px(c.mar.r)} ${px(c.mar.b)} ${px(c.mar.l)}`;
        td.style.verticalAlign = { t: 'top', ctr: 'middle', b: 'bottom' }[c.anchor] || 'top';
        for (const [k, side] of [['l', 'Left'], ['r', 'Right'], ['t', 'Top'], ['b', 'Bottom']]) {
          const b = c.border[k];
          if (b && b.color && b.color !== 'none') td.style[`border${side}`] = `${px(b.w || 1)} solid ${b.color}`;
        }
        if (c.tx) for (const p of paraEls(c.tx)) td.appendChild(p);
        tr.appendChild(td);
      }
      tbl.appendChild(tr);
    }
    return tbl;
  }

  function shapeEl(s, opts) {
    const x = s.xfrm || { x: 0, y: 0, w: 0, h: 0, rot: 0 };
    const el = h('div', 'pd-shape pd-k-' + s.kind);
    el.style.left = px(x.x); el.style.top = px(x.y); el.style.width = px(Math.max(x.w, 0)); el.style.height = px(Math.max(x.h, 0));
    const tf = [];
    if (x.rot) tf.push(`rotate(${x.rot}deg)`);
    if (tf.length) el.style.transform = tf.join(' ');
    if (s.hidden) el.style.display = 'none';
    if (s.name) el.title = s.name;
    const flip = (node) => {
      const f = [];
      if (x.flipH) f.push('scaleX(-1)');
      if (x.flipV) f.push('scaleY(-1)');
      if (f.length) { node.style.transform = f.join(' '); node.style.transformOrigin = 'center'; }
    };
    if (s.kind === 'sp' || s.kind === 'cxn') {
      const g = geomSvg(s, x.w, x.h);
      if (g) { flip(g); el.appendChild(g); }
      if (s.tx && s.tx.paras.some((p) => p.text.trim() || p.bullet)) el.appendChild(textBox(s.tx, x.w, x.h));
    } else if (s.kind === 'pic') {
      const wrap = h('div', 'pd-pic');
      if (s.img && s.img.url) {
        const img = h('img');
        img.src = s.img.url; img.alt = s.descr || s.name; img.draggable = false;
        const c = s.crop || { l: 0, t: 0, r: 0, b: 0 };
        const fw = 1 - c.l - c.r || 1, fh = 1 - c.t - c.b || 1;
        img.style.width = px(x.w / fw); img.style.height = px(x.h / fh);
        img.style.left = px((-c.l * x.w) / fw); img.style.top = px((-c.t * x.h) / fh);
        flip(img);
        wrap.appendChild(img);
      } else {
        wrap.classList.add('pd-ph');
        wrap.textContent = s.img && s.img.external ? '链接图片（未嵌入）' : `图片无法预览（${(s.img && s.img.path || '').split('.').pop().toUpperCase() || '缺失'}）`;
      }
      if (s.media) { const m = h('div', 'pd-media'); m.textContent = `▶ ${s.media}`; wrap.appendChild(m); }
      if (s.line && s.line.color && s.line.color !== 'none') wrap.style.outline = `${px(s.line.w || 1)} solid ${s.line.color}`;
      if (s.shadow) wrap.style.filter = `drop-shadow(${px(s.shadow.dx)} ${px(s.shadow.dy)} ${px(s.shadow.blur / 2)} ${s.shadow.color})`;
      el.appendChild(wrap);
    } else if (s.kind === 'tbl') {
      el.appendChild(tableEl(s.table));
    } else if (s.kind === 'grp') {
      const ch = x.ch || { x: 0, y: 0, w: x.w, h: x.h };
      const inner = h('div', 'pd-grp');
      inner.style.width = px(ch.w); inner.style.height = px(ch.h);
      inner.style.left = px(0); inner.style.top = px(0);
      inner.style.transform = `scale(${ch.w ? x.w / ch.w : 1}, ${ch.h ? x.h / ch.h : 1})`;
      for (const c of s.children) {
        const ce = shapeEl(Object.assign({}, c, { xfrm: c.xfrm && Object.assign({}, c.xfrm, { x: c.xfrm.x - ch.x, y: c.xfrm.y - ch.y }) }), opts);
        inner.appendChild(ce);
      }
      el.appendChild(inner);
    } else if (s.chart && s.chart.series.length && CHART[s.chart.type]) {
      el.appendChild(CHART[s.chart.type](s.chart, x.w, x.h));
    } else {
      const box = h('div', 'pd-ph');
      box.innerHTML = '';
      const t = h('b'); t.textContent = s.label || s.name || '不支持的对象';
      box.appendChild(t);
      const sub = h('span'); sub.textContent = (s.sub ? s.sub + ' · ' : '') + '此类对象暂不渲染';
      box.appendChild(sub);
      el.appendChild(box);
    }
    return el;
  }

  // ------------------------------------------------------------------ charts (bar/col/line/area/pie/doughnut, from cached values)
  function niceScale(lo, hi, n = 5) {
    if (lo === hi) hi = lo + 1;
    const span = hi - lo, raw = span / n, mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((v) => span / v <= n) || raw;
    return { lo: Math.floor(lo / step) * step, hi: Math.ceil(hi / step) * step, step };
  }
  const fmtNum = (v, step) => v.toFixed(step < 1 ? Math.min(4, Math.ceil(-Math.log10(step) - 1e-9)) : 0);
  const textW = (t, fs) => Array.from(String(t)).reduce((n, ch) => n + (ch.charCodeAt(0) > 0x2e80 ? fs : fs * 0.56), 0);
  function chartFrame(c, w, hh) {
    const svg = sv('svg', { class: 'pd-chart', width: w, height: hh, viewBox: `0 0 ${w} ${hh}` });
    const fs = c.fontSize * PT;
    const col = '#404040';
    svg.style.fontFamily = '"Calibri", "Microsoft YaHei", sans-serif';
    let top = 8;
    if (c.title) {
      const t = sv('text', { x: w / 2, y: fs * 1.3 + 4, 'text-anchor': 'middle', 'font-size': fs * 1.2, fill: col, 'font-weight': 600 });
      t.textContent = c.title; svg.appendChild(t); top = fs * 1.3 + 16;
    }
    let bottom = hh - 8;
    const pie = c.type === 'pie' || c.type === 'doughnut';
    if (c.legend || pie) {
      const items = pie ? c.cats.map((cat, i) => ({ name: cat, color: c.pointColors[i] })) : c.series.map((se) => ({ name: se.name, color: se.color }));
      const lf = fs * 0.9;
      const widths = items.map((it) => lf * 1.3 + textW(it.name, lf) + 12);
      let lx = Math.max(4, (w - widths.reduce((a, b) => a + b, 0)) / 2);
      const ly = hh - lf * 0.5 - 4;
      items.forEach((it, i) => {
        svg.appendChild(sv('rect', { x: lx, y: ly - lf * 0.75, width: lf * 0.8, height: lf * 0.8, fill: it.color }));
        const t = sv('text', { x: lx + lf * 1.1, y: ly, 'font-size': lf, fill: col }); t.textContent = it.name; svg.appendChild(t);
        lx += widths[i];
      });
      bottom = ly - lf * 1.5;
    }
    return { svg, top, bottom, fs, col };
  }
  function axisChart(c, w, hh) {
    const F = chartFrame(c, w, hh);
    const { svg, fs, col } = F;
    const horiz = c.type === 'bar' && c.barDir === 'bar';
    const stacked = /stacked/i.test(c.grouping || '');
    const pct = c.grouping === 'percentStacked';
    const n = c.cats.length;
    let lo = 0, hi = 0;
    for (let i = 0; i < n; i++) {
      if (stacked) { let pos = 0, neg = 0; for (const s of c.series) { const v = s.vals[i] || 0; if (v >= 0) pos += v; else neg += v; } hi = Math.max(hi, pct ? 100 : pos); lo = Math.min(lo, pct ? 0 : neg); }
      else for (const s of c.series) { const v = s.vals[i]; if (v != null) { hi = Math.max(hi, v); lo = Math.min(lo, v); } }
    }
    const sc = niceScale(lo, hi);
    const lf = fs * 0.85;
    const labW = Math.max(textW(fmtNum(sc.lo, sc.step) + (pct ? '%' : ''), lf), textW(fmtNum(sc.hi, sc.step) + (pct ? '%' : ''), lf)) + 8;
    const catLabW = horiz ? Math.min(w * 0.35, Math.max(...c.cats.map((t) => textW(t, lf))) + 10) : 0;
    const L = 6 + (horiz ? catLabW : labW), R = w - 10 - (horiz ? labW / 2 : 0), T = F.top, B = F.bottom - lf * 1.6;
    const vpos = (v) => (horiz ? L + ((v - sc.lo) / (sc.hi - sc.lo)) * (R - L) : B - ((v - sc.lo) / (sc.hi - sc.lo)) * (B - T));
    for (let v = sc.lo; v <= sc.hi + sc.step / 2; v += sc.step) {
      const p = vpos(v);
      svg.appendChild(horiz ? sv('line', { x1: p, x2: p, y1: T, y2: B, stroke: '#d9d9d9', 'stroke-width': 1 }) : sv('line', { x1: L, x2: R, y1: p, y2: p, stroke: '#d9d9d9', 'stroke-width': 1 }));
      const t = horiz ? sv('text', { x: p, y: B + lf * 1.2, 'text-anchor': 'middle', 'font-size': lf, fill: col }) : sv('text', { x: L - 6, y: p + lf * 0.35, 'text-anchor': 'end', 'font-size': lf, fill: col });
      t.textContent = fmtNum(v, sc.step) + (pct ? '%' : ''); svg.appendChild(t);
    }
    const band = (horiz ? B - T : R - L) / Math.max(1, n);
    const zero = vpos(Math.max(sc.lo, Math.min(0, sc.hi)));
    c.cats.forEach((cat, i) => {
      const mid = (horiz ? T : L) + band * (i + 0.5);
      const t = horiz ? sv('text', { x: L - 6, y: mid + lf * 0.35, 'text-anchor': 'end', 'font-size': lf, fill: col }) : sv('text', { x: mid, y: B + lf * 1.25, 'text-anchor': 'middle', 'font-size': lf, fill: col });
      t.textContent = cat; svg.appendChild(t);
    });
    if (c.type === 'bar') {
      const gw = band * 0.68, k = stacked ? 1 : c.series.length, bw = gw / k;
      for (let i = 0; i < n; i++) {
        let accP = 0, accN = 0;
        const tot = pct ? c.series.reduce((a, s) => a + Math.abs(s.vals[i] || 0), 0) || 1 : 1;
        c.series.forEach((s, si) => {
          let v = s.vals[i]; if (v == null) return;
          if (pct) v = (v / tot) * 100;
          let a0, a1;
          if (stacked) { if (v >= 0) { a0 = vpos(accP); accP += v; a1 = vpos(accP); } else { a0 = vpos(accN); accN += v; a1 = vpos(accN); } }
          else { a0 = zero; a1 = vpos(v); }
          const off = (horiz ? T : L) + band * i + (band - gw) / 2 + (stacked ? 0 : bw * si);
          const r = horiz ? { x: Math.min(a0, a1), y: off, width: Math.abs(a1 - a0), height: bw * 0.92 } : { x: off, y: Math.min(a0, a1), width: bw * 0.92, height: Math.abs(a1 - a0) };
          r.fill = c.varyColors && c.series.length === 1 ? c.pointColors[i] : s.color;
          svg.appendChild(sv('rect', r));
        });
      }
    } else {
      c.series.forEach((s) => {
        const pts = [];
        for (let i = 0; i < n; i++) if (s.vals[i] != null) pts.push([L + band * (i + 0.5), vpos(s.vals[i])]);
        if (!pts.length) return;
        if (c.type === 'area') svg.appendChild(sv('path', { d: `M${pts[0][0]} ${zero} L${pts.map((p) => p.join(' ')).join(' L')} L${pts[pts.length - 1][0]} ${zero} Z`, fill: s.color, opacity: 0.75 }));
        else {
          svg.appendChild(sv('polyline', { points: pts.map((p) => p.join(',')).join(' '), fill: 'none', stroke: s.color, 'stroke-width': Math.max(2, fs * 0.16) }));
          for (const p of pts) svg.appendChild(sv('circle', { cx: p[0], cy: p[1], r: Math.max(2.5, fs * 0.22), fill: s.color }));
        }
      });
    }
    svg.appendChild(horiz ? sv('line', { x1: zero, x2: zero, y1: T, y2: B, stroke: '#8c8c8c' }) : sv('line', { x1: L, x2: R, y1: zero, y2: zero, stroke: '#8c8c8c' }));
    return svg;
  }
  function pieChart(c, w, hh) {
    const F = chartFrame(c, w, hh);
    const { svg, fs } = F;
    const s = c.series[0];
    const tot = s.vals.reduce((a, v) => a + Math.max(0, v || 0), 0) || 1;
    const cx = w / 2, cy = (F.top + F.bottom) / 2, r = Math.max(4, Math.min(w, F.bottom - F.top) / 2 - 6);
    let a = -Math.PI / 2;
    s.vals.forEach((v, i) => {
      const da = (Math.max(0, v || 0) / tot) * Math.PI * 2;
      if (da <= 0) return;
      const x1 = cx + r * Math.cos(a), y1 = cy + r * Math.sin(a), x2 = cx + r * Math.cos(a + da), y2 = cy + r * Math.sin(a + da);
      const d = da >= Math.PI * 2 - 1e-6 ? `M${cx - r} ${cy} A${r} ${r} 0 1 1 ${cx + r} ${cy} A${r} ${r} 0 1 1 ${cx - r} ${cy} Z` : `M${cx} ${cy} L${x1} ${y1} A${r} ${r} 0 ${da > Math.PI ? 1 : 0} 1 ${x2} ${y2} Z`;
      svg.appendChild(sv('path', { d, fill: c.pointColors[i], stroke: '#fff', 'stroke-width': 1.5 }));
      const m = a + da / 2;
      if (da > 0.25) {
        const t = sv('text', { x: cx + r * 0.68 * Math.cos(m), y: cy + r * 0.68 * Math.sin(m) + fs * 0.3, 'text-anchor': 'middle', 'font-size': fs * 0.85, fill: '#fff', 'font-weight': 600 });
        t.textContent = Math.round((v / tot) * 100) + '%'; svg.appendChild(t);
      }
      a += da;
    });
    if (c.type === 'doughnut') svg.appendChild(sv('circle', { cx, cy, r: r * (c.hole || 0.5), fill: '#fff' }));
    return svg;
  }
  const CHART = { bar: axisChart, line: axisChart, area: axisChart, pie: pieChart, doughnut: pieChart };

  function slide(sl, deck, opts = {}) {
    const root = h('div', 'pd-slide');
    root.style.width = px(deck.w); root.style.height = px(deck.h);
    root.style.background = cssFill(sl.bg) === 'transparent' ? '#fff' : cssFill(sl.bg);
    if (sl.broken) {
      const m = h('div', 'pd-ph'); m.style.inset = '0'; m.style.position = 'absolute';
      m.textContent = '本页解析失败：' + sl.broken; root.appendChild(m); return root;
    }
    for (const d of sl.deco) { const e = shapeEl(d, opts); e.classList.add('pd-deco'); root.appendChild(e); }
    sl.shapes.forEach((s, i) => {
      const e = shapeEl(s, opts);
      e.dataset.shape = String(i + 1);
      root.appendChild(e);
    });
    return root;
  }

  // shrink text of normAutofit bodies until it fits (needs the element laid out)
  function autofit(root) {
    for (const box of root.querySelectorAll('.pd-tx[data-fit]')) {
      const inner = box.firstElementChild;
      const fits = () => inner.offsetHeight <= box.clientHeight + 1;
      if (fits()) continue;
      let lo = 0.3, hi = +box.style.getPropertyValue('--fs') || 1;
      for (let i = 0; i < 7; i++) {
        const mid = (lo + hi) / 2;
        box.style.setProperty('--fs', mid.toFixed(3));
        if (fits()) lo = mid; else hi = mid;
      }
      box.style.setProperty('--fs', lo.toFixed(3));
    }
  }

  window.PPTXRender = { slide, autofit };
})();
