/* pptx-deck: PresentationML parser (JSZip + DOMParser, no build step).
 * PPTX.parse(arrayBuffer, {images:true}) -> deck model:
 *   {w, h, slides:[{index, path, bg, shapes:[shape], deco:[shape], notes, title, sig}], warnings:[...], revoke()}
 * Every geometry value is in slide pixels (EMU / 9525, i.e. 96 dpi); font sizes in px as well.
 * Inheritance resolved here (placeholder position / bodyPr / lstStyle chain layout -> master -> txStyles -> presentation
 * defaults, theme colours through clrMap, style matrix fillRef/lnRef/effectRef/fontRef), so rendering stays a pure
 * function of the model. */
(function () {
  'use strict';
  const EMU = 9525;          // EMU per px
  const PT = 96 / 72;        // px per pt

  // ---------------------------------------------------------------- xml helpers (namespace agnostic, local names)
  const kids = (el, name) => (el ? Array.from(el.children).filter((c) => !name || c.localName === name) : []);
  const kid = (el, ...names) => {
    let cur = el;
    for (const n of names) { if (!cur) return null; cur = Array.from(cur.children).find((c) => c.localName === n) || null; }
    return cur;
  };
  const at = (el, name) => {
    if (!el) return null;
    if (el.hasAttribute(name)) return el.getAttribute(name);
    for (const a of el.attributes) if (a.localName === name) return a.value;
    return null;
  };
  const rid = (el) => { if (!el) return null; for (const a of el.attributes) if (a.localName === 'id' && a.namespaceURI) return a.value; return null; };
  const num = (el, name, d) => { const v = at(el, name); return v == null || v === '' ? d : +v; };
  const bool = (el, name) => { const v = at(el, name); return v == null ? undefined : v === '1' || v === 'true'; };
  const parseXml = (s) => new DOMParser().parseFromString(s, 'application/xml');

  function resolvePath(base, target) {
    if (target.startsWith('/')) return target.slice(1);
    const parts = base.split('/'); parts.pop();
    for (const seg of target.split('/')) {
      if (seg === '..') parts.pop(); else if (seg && seg !== '.') parts.push(seg);
    }
    return parts.join('/');
  }

  // ---------------------------------------------------------------- colour maths
  const PRESET = { black: '000000', white: 'FFFFFF', red: 'FF0000', green: '008000', blue: '0000FF', yellow: 'FFFF00', gray: '808080', grey: '808080',
    darkGray: 'A9A9A9', lightGray: 'D3D3D3', orange: 'FFA500', purple: '800080', navy: '000080', teal: '008080', silver: 'C0C0C0', maroon: '800000' };
  const SYS = { windowText: '000000', window: 'FFFFFF', btnFace: 'F0F0F0', btnText: '000000', highlight: '3399FF', highlightText: 'FFFFFF', grayText: '6D6D6D' };
  function hexToRgb(h) { h = (h || '000000').replace('#', ''); return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)]; }
  function rgbToHsl([r, g, b]) {
    r /= 255; g /= 255; b /= 255;
    const mx = Math.max(r, g, b), mn = Math.min(r, g, b); let h = 0, s = 0; const l = (mx + mn) / 2;
    if (mx !== mn) {
      const d = mx - mn; s = l > 0.5 ? d / (2 - mx - mn) : d / (mx + mn);
      h = mx === r ? (g - b) / d + (g < b ? 6 : 0) : mx === g ? (b - r) / d + 2 : (r - g) / d + 4; h /= 6;
    }
    return [h, s, l];
  }
  function hslToRgb([h, s, l]) {
    if (s === 0) return [l * 255, l * 255, l * 255];
    const f = (p, q, t) => { if (t < 0) t += 1; if (t > 1) t -= 1; if (t < 1 / 6) return p + (q - p) * 6 * t; if (t < 1 / 2) return q; if (t < 2 / 3) return p + (q - p) * (2 / 3 - t) * 6; return p; };
    const q = l < 0.5 ? l * (1 + s) : l + s - l * s, p = 2 * l - q;
    return [f(p, q, h + 1 / 3) * 255, f(p, q, h) * 255, f(p, q, h - 1 / 3) * 255];
  }
  const clamp01 = (v) => Math.max(0, Math.min(1, v));
  function applyMods(rgb, el) {
    let a = 1;
    for (const m of kids(el)) {
      const v = num(m, 'val', 100000) / 100000;
      let hsl;
      switch (m.localName) {
        case 'alpha': a = v; break;
        case 'alphaMod': a *= v; break;
        case 'lumMod': hsl = rgbToHsl(rgb); hsl[2] = clamp01(hsl[2] * v); rgb = hslToRgb(hsl); break;
        case 'lumOff': hsl = rgbToHsl(rgb); hsl[2] = clamp01(hsl[2] + v); rgb = hslToRgb(hsl); break;
        case 'satMod': hsl = rgbToHsl(rgb); hsl[1] = clamp01(hsl[1] * v); rgb = hslToRgb(hsl); break;
        case 'tint': rgb = rgb.map((c) => c * v + 255 * (1 - v)); break;   // towards white
        case 'shade': rgb = rgb.map((c) => c * v); break;                   // towards black
        case 'inv': rgb = rgb.map((c) => 255 - c); break;
        case 'gray': { const g = 0.3 * rgb[0] + 0.59 * rgb[1] + 0.11 * rgb[2]; rgb = [g, g, g]; break; }
        default: break;
      }
    }
    return { rgb: rgb.map((c) => Math.round(Math.max(0, Math.min(255, c)))), a };
  }
  const css = (c) => (c ? (c.a >= 0.999 ? `rgb(${c.rgb.join(',')})` : `rgba(${c.rgb.join(',')},${+c.a.toFixed(3)})`) : null);

  // ctx = {theme:{colors, fonts, fmt}, clrMap, phClr}
  function colorOf(container, ctx) {
    if (!container) return null;
    const el = ['srgbClr', 'schemeClr', 'sysClr', 'prstClr', 'scrgbClr', 'hslClr'].map((n) => kid(container, n)).find(Boolean)
      || (['srgbClr', 'schemeClr', 'sysClr', 'prstClr', 'scrgbClr', 'hslClr'].includes(container.localName) ? container : null);
    if (!el) return null;
    let rgb;
    switch (el.localName) {
      case 'srgbClr': rgb = hexToRgb(at(el, 'val')); break;
      case 'sysClr': rgb = hexToRgb(at(el, 'lastClr') || SYS[at(el, 'val')] || '000000'); break;
      case 'prstClr': rgb = hexToRgb(PRESET[at(el, 'val')] || '000000'); break;
      case 'scrgbClr': rgb = ['r', 'g', 'b'].map((k) => Math.round(255 * Math.pow(clamp01(num(el, k, 0) / 100000), 1 / 2.2))); break;
      case 'hslClr': rgb = hslToRgb([num(el, 'hue', 0) / 21600000, num(el, 'sat', 0) / 100000, num(el, 'lum', 0) / 100000]); break;
      case 'schemeClr': {
        let key = at(el, 'val');
        if (key === 'phClr') { if (ctx.phClr) return applyColorMods(ctx.phClr, el); key = 'tx1'; }
        const mapped = (ctx.clrMap && ctx.clrMap[key]) || key;
        const base = ctx.theme.colors[mapped] || ctx.theme.colors[key];
        rgb = base ? base.slice() : [0, 0, 0];
        break;
      }
      default: rgb = [0, 0, 0];
    }
    return applyMods(rgb, el);
  }
  function applyColorMods(c, el) { const r = applyMods(c.rgb.slice(), el); r.a *= c.a; return r; }

  // ---------------------------------------------------------------- fills / lines / effects
  function fillOf(spPr, ctx, pkg, relsOf) {
    if (!spPr) return undefined;
    for (const c of kids(spPr)) {
      switch (c.localName) {
        case 'noFill': return { type: 'none' };
        case 'solidFill': return { type: 'solid', color: css(colorOf(c, ctx)) };
        case 'gradFill': {
          const stops = kids(kid(c, 'gsLst'), 'gs').map((g) => ({ pos: num(g, 'pos', 0) / 1000, color: css(colorOf(g, ctx)) })).sort((a, b) => a.pos - b.pos);
          const lin = kid(c, 'lin');
          const path = kid(c, 'path');
          if (!stops.length) return undefined;
          return { type: 'grad', stops, angle: lin ? num(lin, 'ang', 0) / 60000 : 90, radial: !!path };
        }
        case 'blipFill': {
          const blip = kid(c, 'blip');
          const rid = at(blip, 'embed');
          const target = rid && relsOf && relsOf[rid];
          return target ? { type: 'img', path: target.path } : { type: 'none' };
        }
        case 'pattFill': { const fg = colorOf(kid(c, 'fgClr'), ctx); const bg = colorOf(kid(c, 'bgClr'), ctx); return { type: 'solid', color: css(fg || bg) }; }
        case 'grpFill': return { type: 'grp' };
        default: break;
      }
    }
    return undefined;
  }
  function lineOf(ln, ctx) {
    if (!ln) return undefined;
    const out = {};
    if (at(ln, 'w') != null) out.w = Math.max(0.5, num(ln, 'w', 9525) / EMU);
    if (kid(ln, 'noFill')) out.color = 'none';
    else if (kid(ln, 'solidFill')) out.color = css(colorOf(kid(ln, 'solidFill'), ctx));
    else if (kid(ln, 'gradFill')) { const g = kid(ln, 'gradFill', 'gsLst', 'gs'); out.color = css(colorOf(g, ctx)); }
    const dash = kid(ln, 'prstDash');
    if (dash) out.dash = at(dash, 'val');
    const he = kid(ln, 'headEnd'), te = kid(ln, 'tailEnd');
    if (he && at(he, 'type') && at(he, 'type') !== 'none') out.head = at(he, 'type');
    if (te && at(te, 'type') && at(te, 'type') !== 'none') out.tail = at(te, 'type');
    return out;
  }
  function shadowOf(effectLst, ctx) {
    const sh = kid(effectLst, 'outerShdw');
    if (!sh) return null;
    const dist = num(sh, 'dist', 0) / EMU, dir = (num(sh, 'dir', 0) / 60000) * Math.PI / 180;
    return { dx: +(dist * Math.cos(dir)).toFixed(2), dy: +(dist * Math.sin(dir)).toFixed(2), blur: num(sh, 'blurRad', 0) / EMU, color: css(colorOf(sh, ctx)) || 'rgba(0,0,0,.35)' };
  }

  // ---------------------------------------------------------------- text styles
  const PPR_ATTRS = ['marL', 'indent', 'algn', 'lvl'];
  // parse one lvlNpPr / pPr element into a flat property bag
  function pPrProps(el, ctx) {
    const p = {};
    if (!el) return p;
    for (const k of PPR_ATTRS) if (at(el, k) != null) p[k] = k === 'algn' ? at(el, k) : +at(el, k);
    const sp = (name) => {
      const e = kid(el, name); if (!e) return undefined;
      const pct = kid(e, 'spcPct'), pts = kid(e, 'spcPts');
      if (pct) return { pct: num(pct, 'val', 100000) / 100000 };
      if (pts) return { pts: num(pts, 'val', 0) / 100 };
      return undefined;
    };
    const ls = sp('lnSpc'); if (ls) p.lnSpc = ls;
    const sb = sp('spcBef'); if (sb) p.spcBef = sb;
    const sa = sp('spcAft'); if (sa) p.spcAft = sa;
    if (kid(el, 'buNone')) p.bu = { type: 'none' };
    else if (kid(el, 'buChar')) p.bu = { type: 'char', char: at(kid(el, 'buChar'), 'char') || '•' };
    else if (kid(el, 'buAutoNum')) { const b = kid(el, 'buAutoNum'); p.bu = { type: 'auto', scheme: at(b, 'type') || 'arabicPeriod', startAt: num(b, 'startAt', 1) }; }
    else if (kid(el, 'buBlip')) p.bu = { type: 'char', char: '■' };
    if (kid(el, 'buFont')) p.buFont = at(kid(el, 'buFont'), 'typeface');
    if (kid(el, 'buClr')) p.buClr = css(colorOf(kid(el, 'buClr'), ctx));
    if (kid(el, 'buSzPct')) p.buSz = num(kid(el, 'buSzPct'), 'val', 100000) / 100000;
    const d = kid(el, 'defRPr');
    if (d) p.defRPr = rPrProps(d, ctx);
    return p;
  }
  function rPrProps(el, ctx) {
    const r = {};
    if (!el) return r;
    if (at(el, 'sz') != null) r.sz = num(el, 'sz', 1800) / 100;
    for (const k of ['b', 'i']) { const v = bool(el, k); if (v !== undefined) r[k] = v; }
    if (at(el, 'u') != null) r.u = at(el, 'u') !== 'none';
    if (at(el, 'strike') != null) r.strike = at(el, 'strike') !== 'noStrike';
    if (at(el, 'baseline') != null) r.baseline = num(el, 'baseline', 0) / 1000;
    if (at(el, 'cap') != null) r.cap = at(el, 'cap');
    if (at(el, 'spc') != null) r.spc = num(el, 'spc', 0) / 100;
    const fill = kid(el, 'solidFill') || kid(el, 'gradFill');
    if (fill) r.color = css(colorOf(fill.localName === 'gradFill' ? kid(fill, 'gsLst', 'gs') : fill, ctx));
    if (kid(el, 'noFill')) r.color = 'transparent';
    if (kid(el, 'highlight')) r.hl = css(colorOf(kid(el, 'highlight'), ctx));
    const lat = kid(el, 'latin'), ea = kid(el, 'ea');
    if (lat && at(lat, 'typeface')) r.latin = at(lat, 'typeface');
    if (ea && at(ea, 'typeface')) r.ea = at(ea, 'typeface');
    return r;
  }
  // a "style source" is an lstStyle-like element (lstStyle, titleStyle, bodyStyle, defaultTextStyle)
  function lvlFrom(src, lvl, ctx) {
    if (!src) return {};
    const el = kid(src, `lvl${lvl + 1}pPr`) || (lvl === 0 ? kid(src, 'defPPr') : null);
    return pPrProps(el, ctx);
  }
  function mergeP(base, over) {
    const out = Object.assign({}, base, over);
    out.defRPr = Object.assign({}, base.defRPr || {}, over.defRPr || {});
    return out;
  }

  function fontStack(name, theme, kind) {
    const resolve = (n) => {
      if (!n) return null;
      if (n === '+mj-lt') return theme.fonts.majorLatin; if (n === '+mn-lt') return theme.fonts.minorLatin;
      if (n === '+mj-ea') return theme.fonts.majorEa; if (n === '+mn-ea') return theme.fonts.minorEa;
      if (n.startsWith('+')) return null;
      return n;
    };
    return resolve(name) || (kind === 'ea' ? null : theme.fonts.minorLatin);
  }

  // ---------------------------------------------------------------- package
  class Pkg {
    constructor(zip) { this.zip = zip; this.xmlCache = new Map(); this.relCache = new Map(); }
    has(p) { return !!this.zip.file(p); }
    async xml(p) {
      if (!this.xmlCache.has(p)) {
        const f = this.zip.file(p);
        this.xmlCache.set(p, f ? f.async('string').then(parseXml) : Promise.resolve(null));
      }
      return this.xmlCache.get(p);
    }
    async rels(p) {
      if (!this.relCache.has(p)) {
        this.relCache.set(p, (async () => {
          const parts = p.split('/'); const file = parts.pop();
          const doc = await this.xml(parts.concat('_rels', file + '.rels').join('/'));
          const out = {};
          if (doc) for (const r of doc.documentElement.children) {
            const ext = at(r, 'TargetMode') === 'External';
            out[at(r, 'Id')] = { type: (at(r, 'Type') || '').split('/').pop(), path: ext ? at(r, 'Target') : resolvePath(p, at(r, 'Target')), external: ext };
          }
          return out;
        })());
      }
      return this.relCache.get(p);
    }
    relOfType(rels, type) { return Object.values(rels).find((r) => r.type === type); }
  }

  async function parseTheme(pkg, path) {
    const doc = path && await pkg.xml(path);
    const theme = { colors: {}, fonts: { majorLatin: 'Calibri', minorLatin: 'Calibri', majorEa: null, minorEa: null }, fmt: { fill: [], line: [], effect: [], bg: [] } };
    const defaults = { dk1: '000000', lt1: 'FFFFFF', dk2: '1F497D', lt2: 'EEECE1', accent1: '4F81BD', accent2: 'C0504D', accent3: '9BBB59', accent4: '8064A2', accent5: '4BACC6', accent6: 'F79646', hlink: '0000FF', folHlink: '800080' };
    for (const k in defaults) theme.colors[k] = hexToRgb(defaults[k]);
    if (!doc) return theme;
    const te = doc.documentElement.getElementsByTagNameNS('*', 'themeElements')[0];
    const cs = kid(te, 'clrScheme');
    for (const c of kids(cs)) {
      const v = kid(c, 'srgbClr') ? at(kid(c, 'srgbClr'), 'val') : kid(c, 'sysClr') ? (at(kid(c, 'sysClr'), 'lastClr') || SYS[at(kid(c, 'sysClr'), 'val')]) : null;
      if (v) theme.colors[c.localName] = hexToRgb(v);
    }
    const fs = kid(te, 'fontScheme');
    const fnt = (n, k) => { const e = kid(fs, n, k); return e && at(e, 'typeface') ? at(e, 'typeface') : null; };
    const script = (n) => { const e = kids(kid(fs, n), 'font').find((f) => at(f, 'script') === 'Hans'); return e ? at(e, 'typeface') : null; };
    theme.fonts = {
      majorLatin: fnt('majorFont', 'latin') || 'Calibri', minorLatin: fnt('minorFont', 'latin') || 'Calibri',
      majorEa: fnt('majorFont', 'ea') || script('majorFont'), minorEa: fnt('minorFont', 'ea') || script('minorFont'),
    };
    const fmt = kid(te, 'fmtScheme');
    theme.fmt.fill = kids(kid(fmt, 'fillStyleLst'));
    theme.fmt.line = kids(kid(fmt, 'lnStyleLst'));
    theme.fmt.effect = kids(kid(fmt, 'effectStyleLst'));
    theme.fmt.bg = kids(kid(fmt, 'bgFillStyleLst'));
    return theme;
  }

  // wrap a lone fill element so fillOf can read it
  function fillFromStyleEl(el, ctx) {
    if (!el) return undefined;
    const wrap = el.ownerDocument.createElementNS(el.namespaceURI, 'w');
    wrap.appendChild(el.cloneNode(true));
    return fillOf(wrap, ctx);
  }

  function clrMapOf(el) {
    const m = {};
    if (el) for (const a of el.attributes) m[a.localName] = a.value;
    return m;
  }

  function phInfo(nvPr) {
    const ph = kid(nvPr, 'ph');
    if (!ph) return null;
    return { type: at(ph, 'type') || 'obj', idx: at(ph, 'idx') };
  }
  const nvOf = (el) => kids(el).find((c) => c.localName.startsWith('nv'));
  const masterType = (t) => (t === 'ctrTitle' ? 'title' : t === 'subTitle' || t === 'obj' || t === 'tbl' || t === 'chart' || t === 'pic' || t === 'media' || t === 'clipArt' || t === 'dgm' ? 'body' : t);
  const styleKind = (t) => (t === 'title' || t === 'ctrTitle' ? 'title' : ['body', 'subTitle', 'obj', 'tbl', 'chart', 'pic', 'media', 'clipArt', 'dgm'].includes(t) ? 'body' : 'other');

  function findPh(tree, ph, byTypeOnly) {
    if (!tree || !ph) return null;
    const cands = [];
    for (const sp of tree.getElementsByTagNameNS('*', 'sp')) {
      const info = phInfo(kid(nvOf(sp), 'nvPr'));
      if (info) cands.push({ sp, info });
    }
    if (!byTypeOnly && ph.idx != null) {
      const m = cands.find((c) => c.info.idx === ph.idx);
      if (m) return m.sp;
    }
    const t = byTypeOnly ? masterType(ph.type) : ph.type;
    return (cands.find((c) => c.info.type === t) || cands.find((c) => masterType(c.info.type) === masterType(t)) || {}).sp || null;
  }

  function xfrmOf(el) {
    const x = el && (kid(el, 'xfrm'));
    if (!x) return null;
    const off = kid(x, 'off'), ext = kid(x, 'ext');
    if (!off || !ext) return null;
    const r = { x: num(off, 'x', 0) / EMU, y: num(off, 'y', 0) / EMU, w: num(ext, 'cx', 0) / EMU, h: num(ext, 'cy', 0) / EMU,
      rot: num(x, 'rot', 0) / 60000, flipH: bool(x, 'flipH') || false, flipV: bool(x, 'flipV') || false };
    const co = kid(x, 'chOff'), ce = kid(x, 'chExt');
    if (co && ce) r.ch = { x: num(co, 'x', 0) / EMU, y: num(co, 'y', 0) / EMU, w: num(ce, 'cx', 0) / EMU, h: num(ce, 'cy', 0) / EMU };
    return r;
  }

  // ---------------------------------------------------------------- shapes
  async function parseShapes(container, S) {
    const out = [];
    for (const el of kids(container)) {
      const s = await parseShape(el, S).catch((e) => ({ kind: 'unknown', name: el.localName, why: String(e && e.message || e), xfrm: null }));
      if (s) out.push(s);
    }
    return out;
  }

  function textOf(txBody, S, ph, styleCtx) {
    if (!txBody) return null;
    const ctx = S.ctx;
    const bodyPr = kid(txBody, 'bodyPr');
    const chainBody = [styleCtx.masterPh && kid(styleCtx.masterPh, 'txBody', 'bodyPr'), styleCtx.layoutPh && kid(styleCtx.layoutPh, 'txBody', 'bodyPr'), bodyPr].filter(Boolean);
    const bp = { lIns: 91440, rIns: 91440, tIns: 45720, bIns: 45720, anchor: 't', wrap: 'square', vert: 'horz', autofit: null, fontScale: 1, lnRed: 0 };
    for (const b of chainBody) {
      for (const k of ['lIns', 'rIns', 'tIns', 'bIns']) if (at(b, k) != null) bp[k] = +at(b, k);
      if (at(b, 'anchor')) bp.anchor = at(b, 'anchor');
      if (at(b, 'wrap')) bp.wrap = at(b, 'wrap');
      if (at(b, 'vert')) bp.vert = at(b, 'vert');
      if (kid(b, 'normAutofit')) { bp.autofit = 'norm'; bp.fontScale = num(kid(b, 'normAutofit'), 'fontScale', 100000) / 100000; bp.lnRed = num(kid(b, 'normAutofit'), 'lnSpcReduction', 0) / 100000; }
      else if (kid(b, 'spAutoFit')) bp.autofit = 'shape';
      else if (kid(b, 'noAutofit')) bp.autofit = null;
    }
    for (const k of ['lIns', 'rIns', 'tIns', 'bIns']) bp[k] /= EMU;
    // style sources, lowest priority first
    const srcs = [S.pres.defaultTextStyle];
    if (ph) srcs.push(S.master.txStyles[styleKind(ph.type)]);
    else srcs.push(S.master.txStyles.other);
    srcs.push(styleCtx.masterPh && kid(styleCtx.masterPh, 'txBody', 'lstStyle'));
    srcs.push(styleCtx.layoutPh && kid(styleCtx.layoutPh, 'txBody', 'lstStyle'));
    srcs.push(kid(txBody, 'lstStyle'));
    const theme = S.theme;
    const defaultTx = css({ rgb: theme.colors[(ctx.clrMap && ctx.clrMap.tx1) || 'dk1'] || [0, 0, 0], a: 1 });
    const paras = [];
    const autoCounters = {};
    for (const p of kids(txBody, 'p')) {
      const pPrEl = kid(p, 'pPr');
      const lvl = num(pPrEl, 'lvl', 0);
      let pr = {};
      srcs.forEach((src, i) => {
        if (!src) return;
        pr = mergeP(pr, lvlFrom(src, lvl, ctx));
        if (i === 1 && styleCtx.fontRefColor) pr.defRPr.color = styleCtx.fontRefColor; // style matrix colour sits above master styles
      });
      if (styleCtx.tableTx) pr.defRPr = Object.assign({}, pr.defRPr, styleCtx.tableTx);
      pr = mergeP(pr, pPrProps(pPrEl, ctx));
      const runs = [];
      for (const r of kids(p)) {
        if (r.localName === 'r' || r.localName === 'fld') {
          let t = (kid(r, 't') || {}).textContent || '';
          if (r.localName === 'fld' && at(r, 'type') === 'slidenum') t = String(S.slideNo);
          runs.push({ text: t, rp: Object.assign({}, pr.defRPr, rPrProps(kid(r, 'rPr'), ctx)) });
        } else if (r.localName === 'br') runs.push({ br: true, rp: Object.assign({}, pr.defRPr, rPrProps(kid(r, 'rPr'), ctx)) });
      }
      const endRp = Object.assign({}, pr.defRPr, rPrProps(kid(p, 'endParaRPr'), ctx));
      const text = runs.map((r) => (r.br ? '\n' : r.text)).join('');
      // bullets: only when the paragraph has text
      let bullet = null;
      const bu = pr.bu;
      if (bu && bu.type !== 'none' && text.trim()) {
        if (bu.type === 'char') bullet = { text: bu.char };
        else {
          const key = lvl + '|' + bu.scheme;
          autoCounters[key] = (autoCounters[key] || bu.startAt - 1) + 1;
          bullet = { text: autoNum(bu.scheme, autoCounters[key]) };
        }
        bullet.font = pr.buFont && !pr.buFont.startsWith('+') ? pr.buFont : null;
        bullet.color = pr.buClr || null;
        bullet.sz = pr.buSz || 1;
      }
      if (!(bu && bu.type === 'auto')) for (const k in autoCounters) if (+k.split('|')[0] >= lvl) delete autoCounters[k];
      const fixFont = (rp) => {
        rp.font = fontStack(rp.latin || '+mn-lt', theme, 'latin');
        rp.eaFont = fontStack(rp.ea || '+mn-ea', theme, 'ea');
        if (rp.sz == null) rp.sz = 18;
        if (!rp.color) rp.color = defaultTx;
        return rp;
      };
      runs.forEach((r) => fixFont(r.rp));
      fixFont(endRp);
      paras.push({ lvl, algn: pr.algn || 'l', marL: (pr.marL || 0) / EMU, indent: (pr.indent || 0) / EMU, lnSpc: pr.lnSpc || null, spcBef: pr.spcBef || null, spcAft: pr.spcAft || null,
        bullet, runs, endRp, text });
    }
    return { body: bp, paras, text: paras.map((p) => p.text).join('\n') };
  }

  function autoNum(scheme, n) {
    const roman = (k) => { const m = [[1000, 'M'], [900, 'CM'], [500, 'D'], [400, 'CD'], [100, 'C'], [90, 'XC'], [50, 'L'], [40, 'XL'], [10, 'X'], [9, 'IX'], [5, 'V'], [4, 'IV'], [1, 'I']]; let s = ''; for (const [v, r] of m) while (k >= v) { s += r; k -= v; } return s; };
    const alpha = (k) => { let s = ''; while (k > 0) { k--; s = String.fromCharCode(97 + (k % 26)) + s; k = Math.floor(k / 26); } return s; };
    let core = String(n);
    if (/^alphaLc/.test(scheme)) core = alpha(n); else if (/^alphaUc/.test(scheme)) core = alpha(n).toUpperCase();
    else if (/^romanLc/.test(scheme)) core = roman(n).toLowerCase(); else if (/^romanUc/.test(scheme)) core = roman(n);
    else if (/^circleNum/.test(scheme)) core = String.fromCharCode(0x2460 + n - 1);
    else if (/^ea1ChsPeriod|^ea1ChsPlain/.test(scheme)) core = '一二三四五六七八九十'[n - 1] || String(n);
    if (/ParenBoth$/.test(scheme)) return `(${core})`;
    if (/ParenR$/.test(scheme)) return `${core})`;
    if (/Period$/.test(scheme)) return `${core}.`;
    if (/Minus$/.test(scheme)) return `- ${core} -`;
    return core;
  }

  function styleRefs(styleEl, S) {
    if (!styleEl) return {};
    const out = {};
    const ref = (name) => { const r = kid(styleEl, name); return r ? { idx: num(r, 'idx', 0), color: colorOf(r, S.ctx) } : null; };
    const f = ref('fillRef'), l = ref('lnRef'), e = ref('effectRef'), fo = kid(styleEl, 'fontRef');
    const T = S.theme.fmt;
    if (f && f.idx > 0) {
      const el = f.idx >= 1001 ? T.bg[f.idx - 1001] : T.fill[f.idx - 1];
      out.fill = fillFromStyleEl(el, Object.assign({}, S.ctx, { phClr: f.color }));
    }
    if (l && l.idx > 0 && T.line[l.idx - 1]) out.line = lineOf(T.line[l.idx - 1], Object.assign({}, S.ctx, { phClr: l.color }));
    if (e && e.idx > 0 && T.effect[e.idx - 1]) out.shadow = shadowOf(kid(T.effect[e.idx - 1], 'effectLst'), Object.assign({}, S.ctx, { phClr: e.color }));
    if (fo) { const c = colorOf(fo, S.ctx); if (c) out.fontColor = css(c); }
    return out;
  }

  function geomOf(spPr) {
    const pg = kid(spPr, 'prstGeom');
    if (pg) {
      const av = {};
      for (const gd of kids(kid(pg, 'avLst'), 'gd')) { const m = /val\s+(-?\d+)/.exec(at(gd, 'fmla') || ''); if (m) av[at(gd, 'name')] = +m[1]; }
      return { prst: at(pg, 'prst') || 'rect', av };
    }
    const cg = kid(spPr, 'custGeom');
    if (cg) {
      const paths = kids(kid(cg, 'pathLst'), 'path').map((p) => ({
        w: num(p, 'w', 0), h: num(p, 'h', 0), fill: at(p, 'fill') !== 'none', stroke: at(p, 'stroke') !== '0' && at(p, 'stroke') !== 'false',
        cmds: kids(p).map((c) => ({ op: c.localName, pts: kids(c, 'pt').map((pt) => [num(pt, 'x', 0), num(pt, 'y', 0)]),
          arc: c.localName === 'arcTo' ? { wR: num(c, 'wR', 0), hR: num(c, 'hR', 0), st: num(c, 'stAng', 0) / 60000, sw: num(c, 'swAng', 0) / 60000 } : null })),
      }));
      return { cust: paths };
    }
    return null;
  }

  async function parseShape(el, S) {
    const name = el.localName;
    if (!['sp', 'pic', 'graphicFrame', 'grpSp', 'cxnSp', 'AlternateContent', 'contentPart'].includes(name)) return null;
    if (name === 'AlternateContent') {
      const fb = kid(el, 'Fallback') || kid(el, 'Choice');
      const inner = fb && kids(fb)[0];
      return inner ? parseShape(inner, S) : null;
    }
    const nv = nvOf(el);
    const cNvPr = kid(nv, 'cNvPr');
    const base = { id: at(cNvPr, 'id'), name: at(cNvPr, 'name') || '', descr: at(cNvPr, 'descr') || '', hidden: bool(cNvPr, 'hidden') || false };
    const ph = phInfo(kid(nv, 'nvPr'));
    base.ph = ph;
    if (name === 'contentPart') return Object.assign(base, { kind: 'unknown', label: '墨迹/内容部件', xfrm: null });
    const spPr = kid(el, 'spPr') || kid(el, 'grpSpPr');
    let layoutPh = null, masterPh = null;
    if (ph && S.layoutTree) {
      layoutPh = findPh(S.layoutTree, ph, false);
      masterPh = findPh(S.masterTree, ph, true);
    }
    let xfrm = name === 'graphicFrame' ? xfrmOf(el) : xfrmOf(spPr);
    if (!xfrm && layoutPh) xfrm = xfrmOf(kid(layoutPh, 'spPr'));
    if (!xfrm && masterPh) xfrm = xfrmOf(kid(masterPh, 'spPr'));
    base.xfrm = xfrm;
    const refs = styleRefs(kid(el, 'style'), S);
    if (name === 'grpSp') {
      base.kind = 'grp';
      base.children = await parseShapes(el, S);
      base.text = base.children.map((c) => c.text || '').filter(Boolean).join('\n');
      return base;
    }
    const inh = (fn) => { let v = fn(spPr); if (v === undefined && layoutPh) v = fn(kid(layoutPh, 'spPr')); if (v === undefined && masterPh) v = fn(kid(masterPh, 'spPr')); return v; };
    base.fill = inh((sp) => fillOf(sp, S.ctx, S.pkg, S.rels));
    if (base.fill === undefined) base.fill = refs.fill;
    const ln = inh((sp) => lineOf(kid(sp, 'ln'), S.ctx));
    base.line = Object.assign({}, refs.line || {}, ln || {});
    if (!refs.line && !ln) base.line = null;
    base.shadow = kid(spPr, 'effectLst') ? shadowOf(kid(spPr, 'effectLst'), S.ctx) : refs.shadow || null;
    base.geom = geomOf(spPr) || (layoutPh && geomOf(kid(layoutPh, 'spPr'))) || { prst: 'rect', av: {} };
    if (name === 'sp' || name === 'cxnSp') {
      base.kind = name === 'cxnSp' ? 'cxn' : 'sp';
      base.tx = textOf(kid(el, 'txBody'), S, ph, { layoutPh, masterPh, fontRefColor: refs.fontColor });
      base.text = base.tx ? base.tx.text : '';
      return base;
    }
    if (name === 'pic') {
      base.kind = 'pic';
      const bf = kid(el, 'blipFill');
      const blip = kid(bf, 'blip');
      const rid = at(blip, 'embed') || at(blip, 'link');
      const rel = rid && S.rels[rid];
      base.img = rel ? { path: rel.path, external: rel.external } : null;
      const sr = kid(bf, 'srcRect');
      if (sr) base.crop = { l: num(sr, 'l', 0) / 100000, t: num(sr, 't', 0) / 100000, r: num(sr, 'r', 0) / 100000, b: num(sr, 'b', 0) / 100000 };
      const media = kid(kid(nv, 'nvPr'), 'videoFile') || kid(kid(nv, 'nvPr'), 'audioFile');
      if (media) base.media = media.localName === 'videoFile' ? '视频' : '音频';
      base.text = base.descr || base.name;
      if (base.img && !base.img.external) base.imgHash = await S.hashOf(base.img.path);
      return base;
    }
    // graphicFrame
    const gd = el.getElementsByTagNameNS('*', 'graphicData')[0];
    const uri = at(gd, 'uri') || '';
    if (/table$/.test(uri)) {
      base.kind = 'tbl';
      base.table = await parseTable(kid(gd, 'tbl'), S);
      base.text = base.table.rows.map((r) => r.cells.map((c) => c.tx ? c.tx.text : '').join(' | ')).join('\n');
      return base;
    }
    base.kind = 'unknown';
    base.label = /chart/.test(uri) ? '图表' : /diagram/.test(uri) ? 'SmartArt 图示' : /ole/.test(uri) ? 'OLE 嵌入对象' : '图形对象';
    if (/chart/.test(uri)) {
      const c = kid(gd, 'chart'); const cr = rid(c); const rel = cr && S.rels[cr];
      if (rel) {
        const doc = await S.pkg.xml(rel.path);
        const title = doc && doc.getElementsByTagNameNS('*', 'title')[0];
        const types = doc ? Array.from(doc.getElementsByTagNameNS('*', 'plotArea')[0]?.children || []).map((n) => n.localName).filter((n) => /Chart$/.test(n)) : [];
        base.label = '图表' + (types.length ? `（${types.join(', ')}）` : '');
        if (title) base.sub = Array.from(title.getElementsByTagNameNS('*', 't')).map((t) => t.textContent).join('');
        if (doc) { try { base.chart = parseChart(doc, S, base.sub); } catch (e) { base.chart = null; } }
        if (base.chart && base.chart.series.length) base.text = [base.sub, ...base.chart.series.map((se) => `${se.name}: ${se.vals.join(', ')}`)].filter(Boolean).join('\n');
      }
    }
    if (!base.text) base.text = base.label + (base.sub ? ' ' + base.sub : '');
    return base;
  }

  // chart part -> {type, barDir, grouping, title, cats, series:[{name, color, vals}], pointColors, legend, fontSize}
  function parseChart(doc, S, title) {
    const root = doc.documentElement;
    const plot = root.getElementsByTagNameNS('*', 'plotArea')[0];
    const typeEl = plot && kids(plot).find((n) => /Chart$/.test(n.localName));
    if (!typeEl) return null;
    const map = { barChart: 'bar', bar3DChart: 'bar', lineChart: 'line', line3DChart: 'line', areaChart: 'area', pieChart: 'pie', pie3DChart: 'pie', doughnutChart: 'doughnut' };
    const type = map[typeEl.localName];
    if (!type) return { type: typeEl.localName, series: [], cats: [] };
    const cache = (el) => {
      const c = el && (el.getElementsByTagNameNS('*', 'strCache')[0] || el.getElementsByTagNameNS('*', 'numCache')[0] || el.getElementsByTagNameNS('*', 'strLit')[0] || el.getElementsByTagNameNS('*', 'numLit')[0]);
      if (!c) return [];
      const out = [];
      for (const pt of kids(c, 'pt')) out[num(pt, 'idx', 0)] = (kid(pt, 'v') || {}).textContent;
      return out;
    };
    const acc = ['accent1', 'accent2', 'accent3', 'accent4', 'accent5', 'accent6'];
    const accent = (i) => {
      const c = S.theme.colors[acc[i % 6]] || [79, 129, 189];
      const k = Math.floor(i / 6);
      return css({ rgb: c.map((v) => Math.round(v * (1 - 0.25 * k))), a: 1 });
    };
    const sers = kids(typeEl, 'ser');
    let cats = [];
    const series = sers.map((se, i) => {
      const c = cache(kid(se, 'cat'));
      if (c.length > cats.length) cats = c;
      const sp = kid(se, 'spPr');
      const f = sp && fillOf(sp, S.ctx);
      const ln = sp && lineOf(kid(sp, 'ln'), S.ctx);
      const color = (f && f.type === 'solid' && f.color) || (type === 'line' && ln && ln.color && ln.color !== 'none' ? ln.color : null) || accent(num(kid(se, 'idx'), 'val', i));
      return { name: cache(kid(se, 'tx'))[0] || `系列 ${i + 1}`, color, vals: cache(kid(se, 'val')).map((v) => (v == null || v === '' ? null : +v)) };
    });
    const n = Math.max(cats.length, ...series.map((s) => s.vals.length));
    for (let i = 0; i < n; i++) if (cats[i] == null) cats[i] = String(i + 1);
    const pointColors = cats.map((_, i) => {
      const dp = sers[0] && kids(sers[0], 'dPt').find((d) => num(kid(d, 'idx'), 'val', -1) === i);
      const f = dp && fillOf(kid(dp, 'spPr'), S.ctx);
      return (f && f.type === 'solid' && f.color) || accent(i);
    });
    const txPr = root.getElementsByTagNameNS('*', 'txPr');
    const defR = txPr.length ? txPr[txPr.length - 1].getElementsByTagNameNS('*', 'defRPr')[0] : null;
    const vary = kid(typeEl, 'varyColors');
    return {
      type, barDir: at(kid(typeEl, 'barDir'), 'val') || 'col', grouping: at(kid(typeEl, 'grouping'), 'val') || 'clustered',
      title: title || null, cats, series, pointColors, varyColors: vary ? at(vary, 'val') === '1' : false,
      legend: !!root.getElementsByTagNameNS('*', 'legend')[0],
      fontSize: defR && at(defR, 'sz') ? Math.min(18, num(defR, 'sz', 1000) / 100) : 10,
      hole: type === 'doughnut' ? num(kid(typeEl, 'holeSize'), 'val', 50) / 100 : 0,
    };
  }


  // python-pptx / PowerPoint default "Medium Style 2 - Accent 1" and friends, used when tableStyles.xml has no definition
  const BUILTIN_TS = {
    '{5C22544A-7EE6-4342-B048-85BDC9FD1C3A}': 'accent1', '{21E4AEA4-8DFA-4A89-87EB-49C32662AFE8}': 'accent2', '{F5AB1C69-6EDB-4FF4-983F-18BD219EF322}': 'accent3',
    '{00A15C55-8517-42AA-B614-E9B94910E393}': 'accent4', '{7DF18680-E054-41AD-8BC1-D1AEF772440D}': 'accent5', '{93296810-A885-4BE3-A3E7-6D5BEEA58F35}': 'accent6',
    '{073A0DAA-6AF3-43AB-8588-CEC1D06C72B9}': 'dk1',
  };
  async function parseTable(tbl, S) {
    const tblPr = kid(tbl, 'tblPr');
    const flags = { firstRow: bool(tblPr, 'firstRow'), lastRow: bool(tblPr, 'lastRow'), bandRow: bool(tblPr, 'bandRow'), firstCol: bool(tblPr, 'firstCol'), bandCol: bool(tblPr, 'bandCol') };
    const styleId = (kid(tblPr, 'tableStyleId') || {}).textContent || S.tableStyleDef || null;
    const style = styleId ? await tableStyle(styleId, S) : null;
    const cols = kids(kid(tbl, 'tblGrid'), 'gridCol').map((g) => num(g, 'w', 0) / EMU);
    const trs = kids(tbl, 'tr');
    const rows = trs.map((tr, ri) => {
      const h = num(tr, 'h', 0) / EMU;
      const part = flags.firstRow && ri === 0 ? 'firstRow' : flags.lastRow && ri === trs.length - 1 ? 'lastRow' : flags.bandRow && ((ri - (flags.firstRow ? 1 : 0)) % 2 === 0) ? 'band1H' : 'band2H';
      const cells = kids(tr, 'tc').map((tc, ci) => {
        const tcPr = kid(tc, 'tcPr');
        const st = style ? Object.assign({}, style.wholeTbl || {}, (style[part] || {})) : {};
        if (style && flags.firstCol && ci === 0 && style.firstCol && part !== 'firstRow') Object.assign(st, style.firstCol);
        const fill = fillOf(tcPr, S.ctx, S.pkg, S.rels);
        const border = {};
        for (const [k, n] of [['l', 'lnL'], ['r', 'lnR'], ['t', 'lnT'], ['b', 'lnB']]) { const l = lineOf(kid(tcPr, n), S.ctx); border[k] = l && l.color ? l : st.border && st.border[k]; }
        return {
          span: num(tc, 'gridSpan', 1), rowSpan: num(tc, 'rowSpan', 1), hMerge: bool(tc, 'hMerge'), vMerge: bool(tc, 'vMerge'),
          fill: fill || st.fill || null, border, anchor: at(tcPr, 'anchor') || 't',
          mar: { l: num(tcPr, 'marL', 91440) / EMU, r: num(tcPr, 'marR', 91440) / EMU, t: num(tcPr, 'marT', 45720) / EMU, b: num(tcPr, 'marB', 45720) / EMU },
          tx: textOf(kid(tc, 'txBody'), S, null, { tableTx: st.tx || null }),
        };
      });
      return { h, cells };
    });
    return { cols, rows };
  }
  async function tableStyle(id, S) {
    if (S.tableStyles[id] !== undefined) return S.tableStyles[id];
    let st = null;
    const doc = await S.pkg.xml('ppt/tableStyles.xml');
    const def = doc && Array.from(doc.getElementsByTagNameNS('*', 'tblStyle')).find((t) => at(t, 'styleId') === id);
    const partOf = (el) => {
      if (!el) return null;
      const out = {};
      const tcs = kid(el, 'tcStyle');
      const f = kid(tcs, 'fill');
      if (f) { const v = fillOf(f, S.ctx); if (v) out.fill = v; }
      const tb = kid(tcs, 'tcBdr');
      if (tb) {
        out.border = {};
        for (const [k, n] of [['l', 'left'], ['r', 'right'], ['t', 'top'], ['b', 'bottom']]) { const ln = kid(tb, n, 'ln'); if (ln) out.border[k] = lineOf(ln, S.ctx); }
        const ih = kid(tb, 'insideH', 'ln'), iv = kid(tb, 'insideV', 'ln');
        if (ih) { out.border.t = out.border.t || lineOf(ih, S.ctx); out.border.b = out.border.b || lineOf(ih, S.ctx); }
        if (iv) { out.border.l = out.border.l || lineOf(iv, S.ctx); out.border.r = out.border.r || lineOf(iv, S.ctx); }
      }
      const tx = kid(el, 'tcTxStyle');
      if (tx) { out.tx = {}; if (at(tx, 'b') === 'on') out.tx.b = true; const c = colorOf(tx, S.ctx); if (c) out.tx.color = css(c); }
      return out;
    };
    if (def) {
      st = {};
      for (const p of ['wholeTbl', 'band1H', 'band2H', 'firstRow', 'lastRow', 'firstCol']) st[p] = partOf(kid(def, p));
    } else if (BUILTIN_TS[id]) {
      const key = BUILTIN_TS[id];
      const base = S.theme.colors[key] || [79, 129, 189];
      const tint = (t) => `rgb(${base.map((c) => Math.round(c * t + 255 * (1 - t))).join(',')})`;
      const white = { w: 1.33, color: 'rgb(255,255,255)' };
      st = {
        wholeTbl: { fill: { type: 'solid', color: tint(0.2) }, border: { l: white, r: white, t: white, b: white }, tx: { color: 'rgb(0,0,0)' } },
        band1H: { fill: { type: 'solid', color: tint(0.4) } },
        band2H: {},
        firstRow: { fill: { type: 'solid', color: `rgb(${base.join(',')})` }, tx: { b: true, color: 'rgb(255,255,255)' }, border: { l: white, r: white, t: white, b: { w: 4, color: 'rgb(255,255,255)' } } },
        lastRow: { fill: { type: 'solid', color: `rgb(${base.join(',')})` }, tx: { b: true, color: 'rgb(255,255,255)' } },
        firstCol: { tx: { b: true } },
      };
    }
    S.tableStyles[id] = st;
    return st;
  }

  async function backgroundOf(cSld, S) {
    const bg = kid(cSld, 'bg');
    if (!bg) return undefined;
    const bgPr = kid(bg, 'bgPr');
    if (bgPr) return fillOf(bgPr, S.ctx, S.pkg, S.rels);
    const ref = kid(bg, 'bgRef');
    if (ref) {
      const idx = num(ref, 'idx', 0);
      const el = idx >= 1001 ? S.theme.fmt.bg[idx - 1001] : S.theme.fmt.fill[idx - 1];
      return fillFromStyleEl(el, Object.assign({}, S.ctx, { phClr: colorOf(ref, S.ctx) }));
    }
    return undefined;
  }

  // cheap content hash (FNV-1a over a strided sample + length) — enough to tell images apart for diffs
  function hashBytes(u8) {
    let h = 0x811c9dc5;
    const step = Math.max(1, Math.floor(u8.length / 4096));
    for (let i = 0; i < u8.length; i += step) { h ^= u8[i]; h = Math.imul(h, 0x01000193) >>> 0; }
    return (h >>> 0).toString(16) + ':' + u8.length;
  }

  async function parse(buf, opts = {}) {
    const zip = await JSZip.loadAsync(buf);
    const pkg = new Pkg(zip);
    const warnings = [];
    const presPath = 'ppt/presentation.xml';
    const pres = await pkg.xml(presPath);
    if (!pres) throw new Error('不是有效的 PPTX：缺少 ppt/presentation.xml');
    const P = pres.documentElement;
    const sz = kid(P, 'sldSz');
    const W = num(sz, 'cx', 9144000) / EMU, H = num(sz, 'cy', 6858000) / EMU;
    const presRels = await pkg.rels(presPath);
    const defaultTextStyle = kid(P, 'defaultTextStyle');
    const tsRel = pkg.relOfType(presRels, 'tableStyles');
    const tsDoc = tsRel ? await pkg.xml(tsRel.path) : null;
    const tableStyleDef = tsDoc ? at(tsDoc.documentElement, 'def') : null;
    const blobUrls = new Map();
    const hashes = new Map();
    const hashOf = async (p) => {
      if (!hashes.has(p)) hashes.set(p, (async () => { const f = zip.file(p); return f ? hashBytes(await f.async('uint8array')) : null; })());
      return hashes.get(p);
    };
    const urlOf = async (p) => {
      if (!opts.images) return null;
      if (!blobUrls.has(p)) {
        blobUrls.set(p, (async () => {
          const f = zip.file(p); if (!f) return null;
          const ext = p.split('.').pop().toLowerCase();
          const type = { png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', gif: 'image/gif', bmp: 'image/bmp', svg: 'image/svg+xml', webp: 'image/webp', tif: 'image/tiff', tiff: 'image/tiff' }[ext];
          if (!type) return null; // emf/wmf etc. cannot be shown by the browser
          return URL.createObjectURL(new Blob([await f.async('uint8array')], { type }));
        })());
      }
      return blobUrls.get(p);
    };
    const masters = new Map();
    async function masterOf(path) {
      if (!masters.has(path)) masters.set(path, (async () => {
        const doc = await pkg.xml(path);
        const rels = await pkg.rels(path);
        const thRel = pkg.relOfType(rels, 'theme');
        const theme = await parseTheme(pkg, thRel && thRel.path);
        const root = doc.documentElement;
        const tx = kid(root, 'txStyles');
        return { path, doc, rels, theme, clrMap: clrMapOf(kid(root, 'clrMap')), tree: kid(root, 'cSld', 'spTree'), cSld: kid(root, 'cSld'),
          txStyles: { title: kid(tx, 'titleStyle'), body: kid(tx, 'bodyStyle'), other: kid(tx, 'otherStyle') } };
      })());
      return masters.get(path);
    }
    const slideIds = kids(kid(P, 'sldIdLst'), 'sldId');
    const slides = [];
    const tableStyles = {};
    for (let i = 0; i < slideIds.length; i++) {
      const rel = presRels[rid(slideIds[i])];
      if (!rel) { warnings.push(`第 ${i + 1} 页：找不到关系 ${rid(slideIds[i])}`); continue; }
      try {
        slides.push(await parseSlide(rel.path, i, at(slideIds[i], 'id')));
      } catch (e) {
        warnings.push(`第 ${i + 1} 页解析失败：${e.message || e}`);
        slides.push({ index: i, path: rel.path, broken: String(e.message || e), shapes: [], deco: [], notes: '', title: '（解析失败）', bg: { type: 'solid', color: '#fff' } });
      }
    }

    async function parseSlide(path, index, sldId) {
      const doc = await pkg.xml(path);
      const rels = await pkg.rels(path);
      const layRel = pkg.relOfType(rels, 'slideLayout');
      const layDoc = layRel ? await pkg.xml(layRel.path) : null;
      const layRels = layRel ? await pkg.rels(layRel.path) : {};
      const mRel = pkg.relOfType(layRels, 'slideMaster');
      const master = mRel ? await masterOf(mRel.path) : { theme: await parseTheme(pkg, null), clrMap: {}, txStyles: {}, tree: null };
      const root = doc.documentElement;
      const layRoot = layDoc && layDoc.documentElement;
      let clrMap = master.clrMap;
      const ovr = kid(root, 'clrMapOvr', 'overrideClrMapping') || (layRoot && kid(layRoot, 'clrMapOvr', 'overrideClrMapping'));
      if (ovr) clrMap = clrMapOf(ovr);
      const ctx = { theme: master.theme, clrMap };
      const S = { pkg, pres: { defaultTextStyle }, master, theme: master.theme, ctx, rels, layoutTree: layRoot && kid(layRoot, 'cSld', 'spTree'), masterTree: master.tree,
        slideNo: index + 1, tableStyles, tableStyleDef, hashOf };
      const cSld = kid(root, 'cSld');
      // background: slide -> layout -> master
      let bg = await backgroundOf(cSld, S);
      if (bg === undefined && layRoot) bg = await backgroundOf(kid(layRoot, 'cSld'), Object.assign({}, S, { rels: layRels }));
      if (bg === undefined && master.cSld) bg = await backgroundOf(master.cSld, Object.assign({}, S, { rels: master.rels }));
      if (!bg) bg = { type: 'solid', color: css({ rgb: master.theme.colors[clrMap.bg1 || 'lt1'] || [255, 255, 255], a: 1 }) };
      const shapes = await parseShapes(kid(cSld, 'spTree'), S);
      // non-placeholder decoration from master and layout (logos, bands), drawn behind slide content
      const deco = [];
      const show = (el) => !el || at(el, 'showMasterSp') !== '0';
      const nonPh = (list) => list.filter((s) => !s.ph);
      if (show(root) && show(layRoot) && master.tree) deco.push(...nonPh(await parseShapes(master.tree, Object.assign({}, S, { rels: master.rels, layoutTree: null }))));
      if (show(root) && layRoot) deco.push(...nonPh(await parseShapes(kid(layRoot, 'cSld', 'spTree'), Object.assign({}, S, { rels: layRels, layoutTree: null }))));
      // notes
      let notes = '';
      const nRel = pkg.relOfType(rels, 'notesSlide');
      if (nRel) {
        const nd = await pkg.xml(nRel.path);
        if (nd) {
          for (const sp of nd.getElementsByTagNameNS('*', 'sp')) {
            const info = phInfo(kid(nvOf(sp), 'nvPr'));
            if (info && info.type === 'body') notes = kids(kid(sp, 'txBody'), 'p').map((p) => Array.from(p.getElementsByTagNameNS('*', 't')).map((t) => t.textContent).join('')).join('\n').trim();
          }
        }
      }
      const titleSh = shapes.find((s) => s.ph && (s.ph.type === 'title' || s.ph.type === 'ctrTitle'));
      const title = (titleSh && titleSh.text) || (shapes.find((s) => s.text) || {}).text || '';
      // resolve image urls (main renderer only)
      const urlify = async (list) => {
        for (const s of list) {
          if (s.img && !s.img.external) s.img.url = await urlOf(s.img.path);
          if (s.fill && s.fill.type === 'img') s.fill.url = await urlOf(s.fill.path);
          if (s.children) await urlify(s.children);
        }
      };
      await urlify(shapes); await urlify(deco);
      if (bg && bg.type === 'img') bg.url = await urlOf(bg.path);
      return { index, path, sldId, bg, shapes, deco, notes, title: title.split('\n')[0].trim(), hidden: at(root, 'show') === '0' };
    }

    return {
      w: W, h: H, slides, warnings,
      revoke() { for (const p of blobUrls.values()) p.then((u) => u && URL.revokeObjectURL(u)); },
    };
  }

  window.PPTX = { parse, EMU, PT };
})();
