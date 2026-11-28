/* xlsx-grid — Excel-like spreadsheet lens (.xlsx/.xlsm/.csv/.tsv).
 * Parsing: SheetJS CE for values/formulas/number formats + JSZip/regex for what CE drops (styles, widths, panes).
 * Rendering: virtual grid (4 freeze quadrants + frozen headers), only visible cells are in the DOM.
 * Diff: per sheet by name, per cell by address against msg.prev. Locators: Sheet!D12, Sheet!B2:D9, Sheet!C:C, Sheet!5:5.
 */
'use strict';
(function () {
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s).replace(/[&<>"]/g, (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[ch]));
  const KEYM = 16384;
  const key = (r, c) => r * KEYM + c;
  function colName(c) { let s = ''; c += 1; while (c > 0) { const m = (c - 1) % 26; s = String.fromCharCode(65 + m) + s; c = (c - m - 1) / 26; } return s; }
  function colIndex(s) { let n = 0; for (let i = 0; i < s.length; i++) n = n * 26 + (s.charCodeAt(i) - 64); return n - 1; }
  const addr = (r, c) => colName(c) + (r + 1);
  const extOf = (n) => { const m = /\.[^./\\]+$/.exec(n || ''); return m ? m[0].toLowerCase() : ''; };
  function qname(n) { return /^[A-Za-z_㐀-鿿豈-﫿぀-ヿ가-힯][\w.㐀-鿿豈-﫿぀-ヿ가-힯]*$/.test(n) && !/^[A-Za-z]{1,3}\d+$/.test(n) ? n : "'" + n.replace(/'/g, "''") + "'"; }
  const HDR_H = 22;

  // ------------------------------------------------------------------------------------------- colours
  const INDEXED = ['000000', 'FFFFFF', 'FF0000', '00FF00', '0000FF', 'FFFF00', 'FF00FF', '00FFFF', '000000', 'FFFFFF', 'FF0000', '00FF00', '0000FF', 'FFFF00', 'FF00FF', '00FFFF',
    '800000', '008000', '000080', '808000', '800080', '008080', 'C0C0C0', '808080', '9999FF', '993366', 'FFFFCC', 'CCFFFF', '660066', 'FF8080', '0066CC', 'CCCCFF',
    '000080', 'FF00FF', 'FFFF00', '00FFFF', '800080', '800000', '008080', '0000FF', '00CCFF', 'CCFFFF', 'CCFFCC', 'FFFF99', '99CCFF', 'FF99CC', 'CC99FF', 'FFCC99',
    '3366FF', '33CCCC', '99CC00', 'FFCC00', 'FF9900', 'FF6600', '666699', '969696', '003366', '339966', '003300', '333300', '993300', '993366', '333399', '333333'];
  function tint(hex, t) {
    if (!t) return hex;
    const n = parseInt(hex, 16); let r = (n >> 16) & 255, g = (n >> 8) & 255, b = n & 255;
    const f = (v) => Math.round(t < 0 ? v * (1 + t) : v + (255 - v) * t);
    r = f(r); g = f(g); b = f(b);
    return ((1 << 24) | (r << 16) | (g << 8) | b).toString(16).slice(1).toUpperCase();
  }
  function colorOf(el, theme) {
    if (!el) return null;
    let hex = null;
    const rgb = el.getAttribute('rgb'), th = el.getAttribute('theme'), ix = el.getAttribute('indexed');
    if (rgb) hex = rgb.length === 8 ? rgb.slice(2) : rgb;
    else if (th != null && theme && theme[+th]) hex = theme[+th];
    else if (ix != null) { if (+ix === 64 || +ix === 65) return null; hex = INDEXED[+ix] || null; }
    if (!hex) return null;
    return '#' + tint(hex, parseFloat(el.getAttribute('tint') || '0'));
  }
  const kids = (el, name) => (el ? Array.from(el.children).filter((k) => k.localName === name) : []);
  const kid = (el, name) => kids(el, name)[0] || null;
  function attrs(s) { const o = {}; s.replace(/([\w:]+)="([^"]*)"/g, (_, k, v) => { o[k] = v; }); return o; }

  // ------------------------------------------------------------------------------------------- styles.xml
  function parseTheme(xml) {
    if (!xml) return null;
    const doc = new DOMParser().parseFromString(xml, 'application/xml');
    const scheme = doc.getElementsByTagNameNS('*', 'clrScheme')[0];
    if (!scheme) return null;
    const get = (n) => { const e = kid(scheme, n); if (!e) return null; const c = e.firstElementChild; return c ? (c.getAttribute('lastClr') || c.getAttribute('val')) : null; };
    // theme colour index order used by SpreadsheetML: lt1, dk1, lt2, dk2, accent1..6, hlink, folHlink
    return [get('lt1'), get('dk1'), get('lt2'), get('dk2'), get('accent1'), get('accent2'), get('accent3'), get('accent4'), get('accent5'), get('accent6'), get('hlink'), get('folHlink')];
  }
  const BORDER_CSS = { thin: '1px solid', hair: '1px dotted', dotted: '1px dotted', dashed: '1px dashed', dashDot: '1px dashed', dashDotDot: '1px dashed',
    medium: '2px solid', mediumDashed: '2px dashed', mediumDashDot: '2px dashed', mediumDashDotDot: '2px dashed', slantDashDot: '2px dashed', thick: '3px solid', double: '3px double' };
  function parseStyles(xml, theme) {
    const doc = new DOMParser().parseFromString(xml, 'application/xml');
    const root = doc.documentElement;
    const numFmts = {};
    kids(kid(root, 'numFmts'), 'numFmt').forEach((n) => { numFmts[+n.getAttribute('numFmtId')] = n.getAttribute('formatCode'); });
    const fonts = kids(kid(root, 'fonts'), 'font').map((f) => {
      const v = (n) => { const e = kid(f, n); return e ? (e.getAttribute('val') == null ? true : e.getAttribute('val')) : null; };
      const on = (n) => { const x = v(n); return x === true || x === '1' || x === 'true'; };
      const u = v('u');
      return { b: on('b'), i: on('i'), u: !!u && u !== 'none', s: on('strike'), sz: parseFloat(v('sz')) || null, name: v('name'), color: colorOf(kid(f, 'color'), theme) };
    });
    const fills = kids(kid(root, 'fills'), 'fill').map((f) => {
      const p = kid(f, 'patternFill');
      if (p) {
        const t = p.getAttribute('patternType');
        if (!t || t === 'none') return null;
        const fg = colorOf(kid(p, 'fgColor'), theme), bg = colorOf(kid(p, 'bgColor'), theme);
        if (t === 'solid') return fg || bg;
        if (t === 'gray125' || t === 'gray0625') return null;
        return fg || bg || '#d9d9d9';
      }
      const g = kid(f, 'gradientFill');
      if (g) { const st = kids(g, 'stop'); const c = st.length ? colorOf(kid(st[0], 'color'), theme) : null; return c; }
      return null;
    });
    const borders = kids(kid(root, 'borders'), 'border').map((b) => {
      const o = {};
      for (const side of ['left', 'right', 'top', 'bottom']) {
        const e = kid(b, side) || (side === 'left' ? kid(b, 'start') : side === 'right' ? kid(b, 'end') : null);
        const st = e && e.getAttribute('style');
        if (st && BORDER_CSS[st]) o[side] = BORDER_CSS[st] + ' ' + (colorOf(kid(e, 'color'), theme) || '#000');
      }
      return o;
    });
    const xfs = kids(kid(root, 'cellXfs'), 'xf').map((x) => {
      const al = kid(x, 'alignment');
      return {
        numFmtId: +(x.getAttribute('numFmtId') || 0), font: fonts[+(x.getAttribute('fontId') || 0)] || null,
        fill: fills[+(x.getAttribute('fillId') || 0)] || null, border: borders[+(x.getAttribute('borderId') || 0)] || null,
        h: al && al.getAttribute('horizontal'), v: al && al.getAttribute('vertical'), wrap: !!al && (al.getAttribute('wrapText') === '1' || al.getAttribute('wrapText') === 'true'),
        indent: al ? +(al.getAttribute('indent') || 0) : 0,
      };
    });
    return { numFmts, fonts, xfs, defaultFont: fonts[0] || null };
  }

  function styleCss(book, s) {
    if (!book.styles || s == null) return book._baseCss || '';
    const cache = book._css || (book._css = []);
    if (cache[s] !== undefined) return cache[s];
    const x = book.styles.xfs[s];
    let css = '';
    if (x) {
      const f = x.font;
      if (f) {
        if (f.b) css += 'font-weight:700;';
        if (f.i) css += 'font-style:italic;';
        if (f.u || f.s) css += 'text-decoration:' + (f.u ? 'underline ' : '') + (f.s ? 'line-through' : '') + ';';
        if (f.color && f.color.toUpperCase() !== '#000000') css += 'color:' + f.color + ';';
        if (f.sz && f.sz !== 11) css += 'font-size:' + (f.sz * 4 / 3).toFixed(2) + 'px;';
        if (f.name && book.styles.defaultFont && f.name !== book.styles.defaultFont.name) css += `font-family:"${f.name.replace(/"/g, '')}",Calibri,"Microsoft YaHei",sans-serif;`;
      }
      if (x.fill) css += 'background:' + x.fill + ';';
      const b = x.border || {};
      if (b.left) css += 'border-left:' + b.left + ';';
      if (b.top) css += 'border-top:' + b.top + ';';
      if (b.right) css += 'border-right:' + b.right + ';';
      if (b.bottom) css += 'border-bottom:' + b.bottom + ';';
      if (x.v === 'center') css += 'align-items:center;'; else if (x.v === 'top') css += 'align-items:flex-start;';
      if (x.indent) css += 'padding-left:' + (3 + x.indent * 9) + 'px;';
    }
    cache[s] = css;
    return css;
  }

  // ------------------------------------------------------------------------------------------- workbook parsing
  function newSheet(name) {
    return { name, cells: new Map(), maxR: -1, maxC: -1, merges: [], colW: new Map(), rowH: new Map(), hiddenC: new Set(), hiddenR: new Set(),
      fr: 0, fc: 0, styleOf: null, colStyle: new Map(), defColW: 64, defRowH: 20 };
  }
  function track(sh, r, c) { if (r > sh.maxR) sh.maxR = r; if (c > sh.maxC) sh.maxC = c; }

  async function readOoxml(buf) {
    const zip = await JSZip.loadAsync(buf);
    const read = (p) => { const f = zip.file(p) || zip.file(p.replace(/^\//, '')); return f ? f.async('string') : Promise.resolve(null); };
    const [wbx, rels] = await Promise.all([read('xl/workbook.xml'), read('xl/_rels/workbook.xml.rels')]);
    const relMap = {};
    let themePath = null, stylesPath = 'xl/styles.xml';
    (rels || '').replace(/<Relationship\b([^>]*)\/?>/g, (_, a) => {
      const o = attrs(a);
      const tgt = o.Target.startsWith('/') ? o.Target.slice(1) : 'xl/' + o.Target.replace(/^\.\//, '');
      relMap[o.Id] = tgt;
      if (/\/theme$/.test(o.Type)) themePath = tgt;
      if (/\/styles$/.test(o.Type)) stylesPath = tgt;
    });
    const sheetPaths = {};
    let activeTab = 0;
    (wbx || '').replace(/<(?:\w+:)?sheet\b([^>]*)\/?>/g, (_, a) => { const o = attrs(a); sheetPaths[unxml(o.name)] = relMap[o['r:id']] || null; });
    const wv = /<(?:\w+:)?workbookView\b([^>]*)>/.exec(wbx || '');
    if (wv) activeTab = +(attrs(wv[1]).activeTab || 0);
    const theme = parseTheme(themePath ? await read(themePath) : null);
    let styles = null;
    try { const sx = await read(stylesPath); if (sx) styles = parseStyles(sx, theme); } catch (e) { console.warn('[xlsx-grid] styles.xml not usable:', e); }
    const sheets = {};
    for (const [name, p] of Object.entries(sheetPaths)) {
      if (!p) continue;
      try { const xml = await read(p); if (xml) sheets[name] = parseSheetXml(xml); } catch (e) { console.warn('[xlsx-grid] sheet xml not usable:', name, e); }
    }
    return { styles, sheets, activeTab };
  }
  function unxml(s) { return (s || '').replace(/&(lt|gt|amp|quot|apos|#\d+|#x[0-9a-f]+);/gi, (m, e) => ({ lt: '<', gt: '>', amp: '&', quot: '"', apos: "'" }[e] || (e[1] === 'x' || e[1] === 'X' ? String.fromCodePoint(parseInt(e.slice(2), 16)) : String.fromCodePoint(+e.slice(1))))); }

  function parseSheetXml(xml) {
    const out = { styleOf: new Map(), cols: [], rows: new Map(), fr: 0, fc: 0, defRowH: null, defColW: null };
    const fp = /<(?:\w+:)?sheetFormatPr\b([^>]*)>/.exec(xml);
    if (fp) { const o = attrs(fp[1]); if (o.defaultRowHeight) out.defRowH = +o.defaultRowHeight; if (o.defaultColWidth) out.defColW = +o.defaultColWidth; else if (o.baseColWidth) out.defColW = +o.baseColWidth + 0.71; }
    const pane = /<(?:\w+:)?pane\b([^>]*)>/.exec(xml);
    if (pane) { const o = attrs(pane[1]); if (o.state === 'frozen' || o.state === 'frozenSplit') { out.fc = Math.round(+(o.xSplit || 0)); out.fr = Math.round(+(o.ySplit || 0)); } }
    xml.replace(/<(?:\w+:)?col\b([^>]*)\/?>/g, (_, a) => { out.cols.push(attrs(a)); return ''; });
    const sd = xml.indexOf('sheetData');
    const body = sd >= 0 ? xml.slice(sd) : xml;
    let row = -1, col = -1;
    const re = /<(?:\w+:)?(row|c)\b([^>]*?)\/?>/g;
    let m;
    while ((m = re.exec(body))) {
      const a = m[2];
      if (m[1] === 'row') {
        const rm = /\br="(\d+)"/.exec(a);
        row = rm ? +rm[1] - 1 : row + 1;
        col = -1;
        if (a.indexOf('ht=') >= 0 || a.indexOf('hidden=') >= 0) {
          const o = attrs(a);
          out.rows.set(row, { ht: o.ht ? +o.ht : null, hidden: o.hidden === '1' || o.hidden === 'true', custom: o.customHeight === '1' });
        }
      } else {
        const rm = /\br="([A-Z]+)(\d+)"/.exec(a);
        if (rm) { col = colIndex(rm[1]); row = +rm[2] - 1; } else col += 1;
        const sm = /\bs="(\d+)"/.exec(a);
        if (sm && sm[1] !== '0') out.styleOf.set(key(row, col), +sm[1]);
      }
    }
    return out;
  }

  async function parseBook(buf, name) {
    const ext = extOf(name);
    if (ext === '.csv' || ext === '.tsv' || ext === '.txt') return parseDelimited(buf, name, ext === '.tsv' ? '\t' : null);
    const wb = XLSX.read(new Uint8Array(buf), { type: 'array', cellFormula: true, cellNF: true, cellDates: false, cellStyles: false, sheetStubs: true });
    let extra = null;
    try { extra = await readOoxml(buf); } catch (e) { console.warn('[xlsx-grid] OOXML side-parse failed, rendering without styles:', e); }
    const book = { kind: 'xlsx', sheets: [], styles: extra && extra.styles, activeTab: extra ? extra.activeTab : 0 };
    wb.SheetNames.forEach((sn, i) => {
      const meta = wb.Workbook && wb.Workbook.Sheets && wb.Workbook.Sheets[i];
      const ws = wb.Sheets[sn] || {};
      const sh = newSheet(sn);
      sh.hidden = !!(meta && meta.Hidden);
      for (const k in ws) {
        if (k.charCodeAt(0) === 33) continue; // '!'
        const cell = ws[k];
        if (!cell || (cell.t === 'z' && !cell.f)) continue;
        const a = XLSX.utils.decode_cell(k);
        // formula without cached result (openpyxl & co.): SheetJS reports a stub with a fake v=0 -> evaluate ourselves
        const c = cell.t === 'z' ? { t: 'n', v: undefined, w: undefined, f: cell.f, z: cell.z } : { t: cell.t, v: cell.v, w: cell.w, f: cell.f, z: cell.z };
        if (cell.t === 'e' && cell.w == null) c.w = '#ERR';
        sh.cells.set(key(a.r, a.c), c);
        track(sh, a.r, a.c);
      }
      (ws['!merges'] || []).forEach((m) => { sh.merges.push({ r0: m.s.r, c0: m.s.c, r1: m.e.r, c1: m.e.c }); track(sh, m.e.r, m.e.c); });
      const x = extra && extra.sheets[sn];
      if (x) {
        sh.styleOf = x.styleOf;
        x.styleOf.forEach((_, k) => track(sh, Math.floor(k / KEYM), k % KEYM));
        sh.fr = x.fr; sh.fc = x.fc;
        if (x.defRowH) sh.defRowH = Math.round(x.defRowH * 4 / 3);
        if (x.defColW) sh.defColW = Math.round(x.defColW * 7 + 5);
        x.cols.forEach((o) => {
          const lo = +o.min - 1, hi = Math.min(+o.max - 1, lo + 16383);
          const hid = o.hidden === '1' || o.hidden === 'true';
          for (let c = lo; c <= hi && c < 16384; c++) {
            if (hid) sh.hiddenC.add(c);
            if (o.width && (o.customWidth === '1' || o.customWidth === 'true' || o.width)) sh.colW.set(c, Math.round(+o.width * 7 + 5));
            if (o.style && o.style !== '0') sh.colStyle.set(c, +o.style);
            if (hi - lo > 300) break; // whole-sheet ranges: apply lazily via default
          }
          if (hi - lo > 300 && o.width) sh.defColW = Math.round(+o.width * 7 + 5);
        });
        x.rows.forEach((o, r) => { if (o.hidden) sh.hiddenR.add(r); if (o.ht) sh.rowH.set(r, Math.max(4, Math.round(o.ht * 4 / 3))); });
      } else {
        (ws['!cols'] || []).forEach((o, c) => { if (o && (o.wpx || o.wch)) sh.colW.set(c, Math.round(o.wpx || o.wch * 7 + 5)); if (o && o.hidden) sh.hiddenC.add(c); });
        (ws['!rows'] || []).forEach((o, r) => { if (o && o.hpx) sh.rowH.set(r, Math.round(o.hpx)); if (o && o.hidden) sh.hiddenR.add(r); });
      }
      book.sheets.push(sh);
    });
    const ev = evaluator(book);
    book.evaluated = ev.run();
    return book;
  }

  function decodeText(buf) {
    const b = new Uint8Array(buf);
    try { return new TextDecoder('utf-8', { fatal: true }).decode(b).replace(/^﻿/, ''); } catch (e) { return new TextDecoder('gb18030').decode(b); }
  }
  function parseDelimited(buf, name, sep) {
    const text = decodeText(buf);
    if (!sep) {
      const first = text.slice(0, 4000).split(/\r?\n/)[0] || '';
      const cnt = (ch) => first.split(ch).length - 1;
      sep = [',', ';', '\t', '|'].sort((a, b) => cnt(b) - cnt(a))[0];
      if (!cnt(sep)) sep = ',';
    }
    const sh = newSheet(name.replace(/\.[^.]+$/, '') || 'Sheet1');
    let r = 0, c = 0, i = 0, field = '', quoted = false;
    const n = text.length;
    const widths = [];
    const push = () => {
      if (field !== '') {
        const num = /^\s*[-+]?(\d{1,3}(,\d{3})+|\d+)?(\.\d+)?([eE][-+]?\d+)?\s*$/.test(field) && /\d/.test(field) && !/^0\d/.test(field.trim());
        const cell = num ? { t: 'n', v: Number(field.replace(/,/g, '')), w: field.trim() } : { t: 's', v: field, w: field };
        sh.cells.set(key(r, c), cell);
        track(sh, r, c);
        if (r < 300) { let L = 0; for (const ch of field.slice(0, 60)) L += ch.charCodeAt(0) > 0x2e80 ? 2 : 1; widths[c] = Math.max(widths[c] || 0, L); }
      }
      field = '';
    };
    while (i < n) {
      const ch = text[i];
      if (quoted) {
        if (ch === '"') { if (text[i + 1] === '"') { field += '"'; i += 2; continue; } quoted = false; i++; continue; }
        field += ch; i++; continue;
      }
      if (ch === '"' && field === '') { quoted = true; i++; continue; }
      if (ch === sep) { push(); c++; i++; continue; }
      if (ch === '\r' || ch === '\n') { push(); r++; c = 0; i += ch === '\r' && text[i + 1] === '\n' ? 2 : 1; continue; }
      field += ch; i++;
    }
    push();
    widths.forEach((w, c2) => sh.colW.set(c2, Math.max(64, Math.min(320, Math.round(w * 7.5 + 14)))));
    return { kind: 'csv', sheets: [sh], styles: null, activeTab: 0, evaluated: 0 };
  }

  // ------------------------------------------------------------------------------------------- formula evaluator
  // Only used for formula cells that carry no cached value (files written by openpyxl & co.).
  function evaluator(book) {
    const byName = new Map(book.sheets.map((s) => [s.name.toLowerCase(), s]));
    const isErr = (v) => v && typeof v === 'object' && 'err' in v;
    const E = (e) => ({ err: e });
    let count = 0;
    function cellVal(sh, r, c) {
      const cell = sh.cells.get(key(r, c));
      if (!cell) return null;
      if (cell.f && (cell.v === undefined || cell.v === null)) {
        if (cell.ev === undefined) {
          if (cell._busy) return E('#REF!');
          cell._busy = true;
          try { cell.ev = run1(sh, cell.f); } catch (e) { cell.ev = E('#NAME?'); }
          cell._busy = false;
          count++;
        }
        return isRange(cell.ev) ? scalar(cell.ev) : cell.ev;
      }
      if (cell.t === 'e') return E(cell.w || '#N/A');
      return cell.v === undefined ? null : cell.v;
    }
    const isRange = (v) => v && typeof v === 'object' && v.rng;
    function scalar(v) { if (isRange(v)) return v.r0 === v.r1 && v.c0 === v.c1 ? cellVal(v.sh, v.r0, v.c0) : cellVal(v.sh, v.r0, v.c0); return v; }
    function* each(v) {
      if (isRange(v)) {
        const r1 = Math.min(v.r1, v.sh.maxR), c1 = Math.min(v.c1, v.sh.maxC);
        for (let r = v.r0; r <= r1; r++) for (let c = v.c0; c <= c1; c++) yield cellVal(v.sh, r, c);
      } else yield v;
    }
    const num = (v) => { if (isErr(v)) throw v; if (typeof v === 'number') return v; if (typeof v === 'boolean') return v ? 1 : 0; if (v == null || v === '') return 0; const n = Number(v); if (isNaN(n)) throw E('#VALUE!'); return n; };
    const str = (v) => (v == null ? '' : typeof v === 'boolean' ? (v ? 'TRUE' : 'FALSE') : String(v));
    function nums(args) { const out = []; for (const a of args) for (const v of each(a)) { if (isErr(v)) throw v; if (typeof v === 'number') out.push(v); else if (!isRange(a) && v != null && v !== '') out.push(num(v)); } return out; }
    function crit(c) {
      c = scalar(c);
      if (typeof c === 'number' || typeof c === 'boolean') return (v) => v === c || (typeof v === 'string' && v !== '' && Number(v) === c);
      const m = /^(<=|>=|<>|<|>|=)?(.*)$/.exec(str(c));
      const op = m[1] || '=', rhs = m[2];
      const rn = rhs !== '' && !isNaN(Number(rhs)) ? Number(rhs) : null;
      const rx = /[*?]/.test(rhs) ? new RegExp('^' + rhs.replace(/[.+^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*').replace(/\?/g, '.') + '$', 'i') : null;
      return (v) => {
        if (rn !== null && typeof v === 'number') {
          return op === '=' ? v === rn : op === '<>' ? v !== rn : op === '<' ? v < rn : op === '>' ? v > rn : op === '<=' ? v <= rn : v >= rn;
        }
        if (rn !== null && op !== '=' && op !== '<>') return false;
        const s = str(v).toLowerCase(), t = rhs.toLowerCase();
        const eq = rx ? rx.test(str(v)) : s === t;
        return op === '<>' ? !eq : op === '=' ? (rhs === '' ? v == null || v === '' : eq) : false;
      };
    }
    function cells(v) { const out = []; for (const x of each(v)) out.push(x); return out; }
    function ifs(pairs) {
      // pairs: [[range, crit], ...] -> mask array
      let mask = null;
      for (const [rg, cr] of pairs) {
        const p = crit(cr), vals = cells(rg);
        if (!mask) mask = vals.map((v) => p(v)); else vals.forEach((v, i) => { mask[i] = mask[i] && p(v); });
      }
      return mask || [];
    }
    const F = {
      SUM: (a) => nums(a).reduce((s, x) => s + x, 0),
      AVERAGE: (a) => { const n = nums(a); if (!n.length) throw E('#DIV/0!'); return n.reduce((s, x) => s + x, 0) / n.length; },
      COUNT: (a) => { let k = 0; for (const x of a) for (const v of each(x)) if (typeof v === 'number') k++; return k; },
      COUNTA: (a) => { let k = 0; for (const x of a) for (const v of each(x)) if (v != null && v !== '') k++; return k; },
      COUNTBLANK: (a) => { let k = 0; for (const v of each(a[0])) if (v == null || v === '') k++; return k; },
      MIN: (a) => { const n = nums(a); return n.length ? Math.min(...n) : 0; },
      MAX: (a) => { const n = nums(a); return n.length ? Math.max(...n) : 0; },
      MEDIAN: (a) => { const n = nums(a).sort((x, y) => x - y); if (!n.length) throw E('#NUM!'); const h = n.length >> 1; return n.length % 2 ? n[h] : (n[h - 1] + n[h]) / 2; },
      ROUND: (a) => { const p = 10 ** num(scalar(a[1] ?? 0)); return Math.round(num(scalar(a[0])) * p) / p; },
      ROUNDUP: (a) => { const p = 10 ** num(scalar(a[1] ?? 0)); const x = num(scalar(a[0])); return Math.sign(x) * Math.ceil(Math.abs(x) * p) / p; },
      ROUNDDOWN: (a) => { const p = 10 ** num(scalar(a[1] ?? 0)); const x = num(scalar(a[0])); return Math.sign(x) * Math.floor(Math.abs(x) * p) / p; },
      INT: (a) => Math.floor(num(scalar(a[0]))),
      ABS: (a) => Math.abs(num(scalar(a[0]))),
      SQRT: (a) => Math.sqrt(num(scalar(a[0]))),
      LN: (a) => Math.log(num(scalar(a[0]))),
      EXP: (a) => Math.exp(num(scalar(a[0]))),
      POWER: (a) => num(scalar(a[0])) ** num(scalar(a[1])),
      MOD: (a) => { const x = num(scalar(a[0])), y = num(scalar(a[1])); return x - y * Math.floor(x / y); },
      IF: (a) => { const c = scalar(a[0]); if (isErr(c)) throw c; return (typeof c === 'string' ? c !== '' : !!c) ? scalar(a[1] ?? true) : scalar(a[2] ?? false); },
      IFERROR: (a) => { try { const v = scalar(a[0]); return isErr(v) ? scalar(a[1]) : v; } catch (e) { return scalar(a[1]); } },
      AND: (a) => { for (const x of a) for (const v of each(x)) if (!v) return false; return true; },
      OR: (a) => { for (const x of a) for (const v of each(x)) if (v) return true; return false; },
      NOT: (a) => !scalar(a[0]),
      CONCATENATE: (a) => a.map((x) => str(scalar(x))).join(''),
      CONCAT: (a) => { let s = ''; for (const x of a) for (const v of each(x)) s += str(v); return s; },
      LEN: (a) => str(scalar(a[0])).length,
      UPPER: (a) => str(scalar(a[0])).toUpperCase(),
      LOWER: (a) => str(scalar(a[0])).toLowerCase(),
      COUNTIF: (a) => ifs([[a[0], a[1]]]).filter(Boolean).length,
      COUNTIFS: (a) => { const p = []; for (let i = 0; i < a.length; i += 2) p.push([a[i], a[i + 1]]); return ifs(p).filter(Boolean).length; },
      SUMIF: (a) => { const m = ifs([[a[0], a[1]]]); const vals = cells(a[2] || a[0]); return m.reduce((s, ok, i) => s + (ok && typeof vals[i] === 'number' ? vals[i] : 0), 0); },
      SUMIFS: (a) => { const p = []; for (let i = 1; i < a.length; i += 2) p.push([a[i], a[i + 1]]); const m = ifs(p); const vals = cells(a[0]); return m.reduce((s, ok, i) => s + (ok && typeof vals[i] === 'number' ? vals[i] : 0), 0); },
      AVERAGEIF: (a) => { const m = ifs([[a[0], a[1]]]); const vals = cells(a[2] || a[0]); let s = 0, k = 0; m.forEach((ok, i) => { if (ok && typeof vals[i] === 'number') { s += vals[i]; k++; } }); if (!k) throw E('#DIV/0!'); return s / k; },
      AVERAGEIFS: (a) => { const p = []; for (let i = 1; i < a.length; i += 2) p.push([a[i], a[i + 1]]); const m = ifs(p); const vals = cells(a[0]); let s = 0, k = 0; m.forEach((ok, i) => { if (ok && typeof vals[i] === 'number') { s += vals[i]; k++; } }); if (!k) throw E('#DIV/0!'); return s / k; },
      STDEV: (a) => { const n = nums(a); if (n.length < 2) throw E('#DIV/0!'); const m = n.reduce((s, x) => s + x, 0) / n.length; return Math.sqrt(n.reduce((s, x) => s + (x - m) ** 2, 0) / (n.length - 1)); },
      TRUE: () => true, FALSE: () => false, PI: () => Math.PI,
    };
    F['STDEV.S'] = F.STDEV;
    F.SUMPRODUCT = (a) => { const arrs = a.map(cells); let s = 0; for (let i = 0; i < arrs[0].length; i++) { let p = 1; for (const ar of arrs) p *= typeof ar[i] === 'number' ? ar[i] : 0; s += p; } return s; };

    const TOK = /\s*(?:("(?:[^"]|"")*")|((?:'(?:[^']|'')+'|[A-Za-z_\u0080-￿][\w.\u0080-￿]*)!\$?[A-Z]{1,3}\$?\d+(?::\$?[A-Z]{1,3}\$?\d+)?)|((?:'(?:[^']|'')+'|[A-Za-z_\u0080-￿][\w.\u0080-￿]*)!\$?[A-Z]{1,3}:\$?[A-Z]{1,3})|([A-Za-z_][A-Za-z0-9_.]*)\s*\(|(\$?[A-Z]{1,3}\$?\d+(?::\$?[A-Z]{1,3}\$?\d+)?)|(\$?[A-Z]{1,3}:\$?[A-Z]{1,3})|(\d+(?:\.\d*)?(?:[eE][-+]?\d+)?|\.\d+)|(TRUE|FALSE)\b|(#[A-Z/0!?]+[!?A]?)|(<=|>=|<>|[-+*/^&=<>%(),:;]))/y;
    function tokenize(src) {
      const out = [];
      TOK.lastIndex = 0;
      let m;
      while (TOK.lastIndex < src.length) {
        const at = TOK.lastIndex;
        m = TOK.exec(src);
        if (!m) { if (/^\s*$/.test(src.slice(at))) break; throw E('#NAME?'); }
        if (m[1]) out.push({ t: 'str', v: m[1].slice(1, -1).replace(/""/g, '"') });
        else if (m[2]) out.push({ t: 'ref', v: m[2] });
        else if (m[3]) out.push({ t: 'ref', v: m[3] });
        else if (m[4]) out.push({ t: 'fn', v: m[4].toUpperCase().replace(/^_XLFN\./, '') });
        else if (m[5]) out.push({ t: 'ref', v: m[5] });
        else if (m[6]) out.push({ t: 'ref', v: m[6] });
        else if (m[7]) out.push({ t: 'num', v: Number(m[7]) });
        else if (m[8]) out.push({ t: 'bool', v: m[8] === 'TRUE' });
        else if (m[9]) out.push({ t: 'err', v: m[9] });
        else if (m[10]) out.push({ t: 'op', v: m[10] });
      }
      return out;
    }
    function resolveRef(sh, txt) {
      let sheet = sh, ref = txt;
      const bang = txt.lastIndexOf('!');
      if (bang >= 0) {
        let sn = txt.slice(0, bang);
        if (sn[0] === "'") sn = sn.slice(1, -1).replace(/''/g, "'");
        sheet = byName.get(sn.toLowerCase());
        if (!sheet) throw E('#REF!');
        ref = txt.slice(bang + 1);
      }
      ref = ref.replace(/\$/g, '');
      const [a, b] = ref.split(':');
      const pa = /^([A-Z]+)(\d+)?$/.exec(a), pb = /^([A-Z]+)(\d+)?$/.exec(b || a);
      const c0 = colIndex(pa[1]), c1 = colIndex(pb[1]);
      const r0 = pa[2] ? +pa[2] - 1 : 0, r1 = pb[2] ? +pb[2] - 1 : 1048575;
      return { rng: true, sh: sheet, r0: Math.min(r0, r1), r1: Math.max(r0, r1), c0: Math.min(c0, c1), c1: Math.max(c0, c1) };
    }
    function run1(sh, src) {
      const toks = tokenize(src.replace(/^=/, ''));
      let i = 0;
      const peek = () => toks[i], next = () => toks[i++];
      const isOp = (v) => peek() && peek().t === 'op' && peek().v === v;
      function cmp() {
        let l = cat();
        while (peek() && peek().t === 'op' && ['=', '<>', '<', '>', '<=', '>='].includes(peek().v)) {
          const op = next().v; const r = cat();
          let a = scalar(l), b = scalar(r);
          if (isErr(a)) throw a; if (isErr(b)) throw b;
          if (typeof a === 'string' && typeof b === 'string') { a = a.toLowerCase(); b = b.toLowerCase(); }
          if (a == null) a = typeof b === 'string' ? '' : 0; if (b == null) b = typeof a === 'string' ? '' : 0;
          l = op === '=' ? a === b : op === '<>' ? a !== b : op === '<' ? a < b : op === '>' ? a > b : op === '<=' ? a <= b : a >= b;
        }
        return l;
      }
      function cat() { let l = add(); while (isOp('&')) { next(); const r = add(); l = str(scalar(l)) + str(scalar(r)); } return l; }
      function add() { let l = mul(); while (isOp('+') || isOp('-')) { const op = next().v; const r = mul(); l = op === '+' ? num(scalar(l)) + num(scalar(r)) : num(scalar(l)) - num(scalar(r)); } return l; }
      function mul() {
        let l = pow();
        while (isOp('*') || isOp('/')) {
          const op = next().v; const r = pow();
          if (op === '*') l = num(scalar(l)) * num(scalar(r)); else { const d = num(scalar(r)); if (d === 0) throw E('#DIV/0!'); l = num(scalar(l)) / d; }
        }
        return l;
      }
      function pow() { let l = un(); while (isOp('^')) { next(); const r = un(); l = num(scalar(l)) ** num(scalar(r)); } return l; }
      function un() { if (isOp('-')) { next(); return -num(scalar(un())); } if (isOp('+')) { next(); return un(); } let v = prim(); while (isOp('%')) { next(); v = num(scalar(v)) / 100; } return v; }
      function prim() {
        const t = next();
        if (!t) throw E('#VALUE!');
        if (t.t === 'num' || t.t === 'str' || t.t === 'bool') return t.v;
        if (t.t === 'err') return E(t.v);
        if (t.t === 'ref') return resolveRef(sh, t.v);
        if (t.t === 'op' && t.v === '(') { const v = cmp(); if (isOp(')')) next(); return v; }
        if (t.t === 'fn') {
          const args = [];
          if (isOp(')')) { next(); } else {
            for (;;) {
              if (isOp(',') || isOp(';')) { args.push(null); next(); continue; }
              args.push(cmp());
              if (isOp(',') || isOp(';')) { next(); continue; }
              if (isOp(')')) { next(); break; }
              throw E('#VALUE!');
            }
          }
          const fn = F[t.v];
          if (!fn) throw E('#NAME?');
          try { return fn(args); } catch (e) { if (isErr(e)) return e; throw e; }
        }
        throw E('#VALUE!');
      }
      try { const v = cmp(); return isRange(v) ? scalar(v) : v; } catch (e) { if (isErr(e)) return e; throw e; }
    }
    return {
      run() {
        for (const sh of book.sheets) for (const [k, cell] of sh.cells) if (cell.f && (cell.v === undefined || cell.v === null)) cellVal(sh, Math.floor(k / KEYM), k % KEYM);
        return count;
      },
    };
  }

  // ------------------------------------------------------------------------------------------- display values
  function rawVal(cell) {
    if (!cell) return null;
    if (cell.f && (cell.v === undefined || cell.v === null)) { const e = cell.ev; return e && typeof e === 'object' ? (e.err || null) : e; }
    return cell.v === undefined ? null : cell.v;
  }
  function fmtCode(book, sh, k, cell) {
    if (cell && cell.z) return cell.z;
    const s = sh.styleOf && sh.styleOf.get(k);
    if (s != null && book.styles && book.styles.xfs[s]) { const id = book.styles.xfs[s].numFmtId; return book.styles.numFmts[id] || id; }
    return 'General';
  }
  function display(book, sh, k, cell) {
    if (!cell) return '';
    if (cell._d !== undefined) return cell._d;
    let d;
    if (cell.f && (cell.v === undefined || cell.v === null)) {
      const e = cell.ev;
      if (e === undefined) d = '=' + cell.f;
      else if (e && typeof e === 'object') d = e.err || '#VALUE!';
      else if (typeof e === 'number') { try { d = XLSX.SSF.format(fmtCode(book, sh, k, cell), e); } catch (x) { d = String(e); } }
      else if (typeof e === 'boolean') d = e ? 'TRUE' : 'FALSE';
      else d = e == null ? '' : String(e);
    } else if (cell.w != null) d = cell.w;
    else if (cell.t === 'b') d = cell.v ? 'TRUE' : 'FALSE';
    else if (typeof cell.v === 'number') { try { d = XLSX.SSF.format(fmtCode(book, sh, k, cell), cell.v); } catch (x) { d = String(cell.v); } }
    else d = cell.v == null ? '' : String(cell.v);
    cell._d = d;
    return d;
  }
  const nonEmpty = (c) => !!c && (!!c.f || (c.v !== undefined && c.v !== null && c.v !== ''));

  // ------------------------------------------------------------------------------------------- diff
  function sameVal(a, b) {
    if (typeof a === 'number' && typeof b === 'number') return Math.abs(a - b) <= 1e-9 * Math.max(1, Math.abs(a), Math.abs(b));
    return String(a == null ? '' : a) === String(b == null ? '' : b);
  }
  function diffBooks(cur, prev) {
    const D = { added: 0, changed: 0, removed: 0, sheets: new Map(), removedSheets: [], list: [] };
    if (!prev) return D;
    const pmap = new Map(prev.sheets.map((s) => [s.name, s]));
    cur.sheets.forEach((sh, si) => {
      const ps = pmap.get(sh.name);
      const marks = new Map();
      const S = { a: 0, c: 0, r: 0, isNew: !ps, marks };
      if (!ps) {
        for (const [k, c] of sh.cells) if (nonEmpty(c)) { marks.set(k, { k: 'a' }); S.a++; }
      } else {
        for (const [k, c] of sh.cells) {
          if (!nonEmpty(c)) continue;
          const pc = ps.cells.get(k);
          if (!nonEmpty(pc)) { marks.set(k, { k: 'a' }); S.a++; continue; }
          if ((c.f || '') !== (pc.f || '') || !sameVal(rawVal(c), rawVal(pc))) {
            marks.set(k, { k: 'c', old: (pc.f ? '=' + pc.f + '  →  ' : '') + display(prev, ps, k, pc), oldF: pc.f ? '=' + pc.f : null, oldD: display(prev, ps, k, pc) });
            S.c++;
          }
        }
        for (const [k, pc] of ps.cells) {
          if (!nonEmpty(pc) || nonEmpty(sh.cells.get(k))) continue;
          marks.set(k, { k: 'r', old: (pc.f ? '=' + pc.f + '  →  ' : '') + display(prev, ps, k, pc), oldD: display(prev, ps, k, pc) });
          S.r++;
          const r = Math.floor(k / KEYM), c = k % KEYM;
          if (r > sh.maxR) sh.maxR = r; if (c > sh.maxC) sh.maxC = c;
        }
      }
      D.added += S.a; D.changed += S.c; D.removed += S.r;
      D.sheets.set(sh.name, S);
      const keys = Array.from(marks.keys()).sort((x, y) => x - y);
      keys.forEach((k) => D.list.push({ si, sheet: sh.name, r: Math.floor(k / KEYM), c: k % KEYM, kind: marks.get(k).k }));
    });
    const names = new Set(cur.sheets.map((s) => s.name));
    prev.sheets.forEach((ps) => {
      if (names.has(ps.name)) return;
      let n = 0; for (const c of ps.cells.values()) if (nonEmpty(c)) n++;
      D.removedSheets.push({ name: ps.name, cells: n });
      D.removed += n;
    });
    return D;
  }

  // ------------------------------------------------------------------------------------------- geometry
  function geo(sh) {
    if (sh.geo) return sh.geo;
    const nRows = Math.max(sh.maxR + 1 + 30, 100, sh.fr + 1), nCols = Math.max(sh.maxC + 1 + 6, 26, sh.fc + 1);
    const colX = new Float64Array(nCols + 1), rowY = new Float64Array(nRows + 1);
    for (let c = 0; c < nCols; c++) colX[c + 1] = colX[c] + (sh.hiddenC.has(c) ? 0 : (sh.colW.get(c) ?? sh.defColW));
    for (let r = 0; r < nRows; r++) rowY[r + 1] = rowY[r] + (sh.hiddenR.has(r) ? 0 : (sh.rowH.get(r) ?? sh.defRowH));
    const mergeAt = new Map(); // key -> merge (for every covered cell incl. anchor)
    sh.merges.forEach((m) => { for (let r = m.r0; r <= m.r1; r++) for (let c = m.c0; c <= m.c1; c++) mergeAt.set(key(r, c), m); });
    const digits = String(nRows).length;
    sh.geo = { nRows, nCols, colX, rowY, mergeAt, HW: Math.max(36, digits * 8 + 14) };
    return sh.geo;
  }
  function bsearch(arr, n, x) { // largest i in [0, n-1] with arr[i] <= x
    let lo = 0, hi = n - 1;
    while (lo < hi) { const mid = (lo + hi + 1) >> 1; if (arr[mid] <= x) lo = mid; else hi = mid - 1; }
    return lo;
  }

  // ------------------------------------------------------------------------------------------- state
  const G = {
    book: null, prev: null, diff: null, si: 0, sel: null, seq: 0, name: '', perSheet: new Map(), chIdx: -1, drag: null,
    flash: null, nav: null, stepN: null, restored: false,
  };
  const scroller = $('scroller'), sizer = $('sizer'), view = $('view');
  const Q = { main: $('q-main'), top: $('q-top'), left: $('q-left'), corner: $('q-corner') };
  const sheet = () => (G.book ? G.book.sheets[G.si] : null);

  function showMsg(t) { const m = $('msg'); m.textContent = t || ''; m.style.display = t ? 'flex' : 'none'; }

  // ------------------------------------------------------------------------------------------- rendering
  let raf = 0;
  function schedule() { if (!raf) raf = requestAnimationFrame(() => { raf = 0; render(); }); }
  function layoutSizer() {
    const sh = sheet(); if (!sh) return;
    const g = geo(sh);
    sizer.style.width = g.HW + g.colX[g.nCols] + 'px';
    sizer.style.height = HDR_H + g.rowY[g.nRows] + 'px';
  }
  function cellsHtml(sh, r0, r1, c0, c1, offX, offY, out) {
    const g = geo(sh), book = G.book;
    const marks = G.diff && G.diff.sheets.get(sh.name) ? G.diff.sheets.get(sh.name).marks : null;
    const seenM = new Set();
    for (let r = r0; r <= r1; r++) {
      const y = g.rowY[r] - offY, h = g.rowY[r + 1] - g.rowY[r];
      if (h <= 0) continue;
      for (let c = c0; c <= c1; c++) {
        const k = key(r, c);
        const m = g.mergeAt.get(k);
        if (m) {
          if (seenM.has(m)) continue;
          seenM.add(m);
          const kk = key(m.r0, m.c0);
          out.push(cellHtml(sh, m.r0, m.c0, kk, g.colX[m.c0] - offX, g.rowY[m.r0] - offY, g.colX[m.c1 + 1] - g.colX[m.c0], g.rowY[m.r1 + 1] - g.rowY[m.r0], marks, ' merged', 0));
          continue;
        }
        const w = g.colX[c + 1] - g.colX[c];
        if (w <= 0) continue;
        out.push(cellHtml(sh, r, c, k, g.colX[c] - offX, y, w, h, marks, '', c1));
      }
    }
  }
  function cellHtml(sh, r, c, k, x, y, w, h, marks, extra, cMax) {
    const book = G.book, cell = sh.cells.get(k);
    let s = sh.styleOf ? sh.styleOf.get(k) : undefined;
    if (s === undefined && !cell) s = sh.colStyle.get(c);
    const x0 = s != null && book.styles ? book.styles.xfs[s] : null;
    let cls = 'xg-cell' + extra;
    let css = `left:${x}px;top:${y}px;width:${w}px;height:${h}px;` + styleCss(book, s);
    let txt = cell ? display(book, sh, k, cell) : '';
    const v = rawVal(cell);
    let hal = x0 && x0.h;
    if (!hal || hal === 'general') hal = typeof v === 'number' ? 'right' : typeof v === 'boolean' || (cell && cell.t === 'e') ? 'center' : 'left';
    if (hal === 'right') css += 'justify-content:flex-end;';
    else if (hal === 'center' || hal === 'centerContinuous' || hal === 'distributed') css += 'justify-content:center;text-align:center;';
    const wrap = x0 && (x0.wrap || x0.h === 'justify' || x0.v === 'justify');
    if (wrap) cls += ' wrap';
    if (cell && cell.f && cell.ev === undefined && (cell.v === undefined || cell.v === null)) cls += ' ftext';
    let inner = esc(txt);
    // Excel-style overflow of left-aligned text into empty neighbours on the right
    if (!wrap && !extra && hal === 'left' && typeof v === 'string' && textW(txt) > w - 6 && cMax !== undefined) {
      const g = geo(sh);
      let c2 = c + 1;
      while (c2 < g.nCols && c2 - c < 12 && !nonEmpty(sh.cells.get(key(r, c2))) && !g.mergeAt.get(key(r, c2))) c2++;
      if (c2 > c + 1) { cls += ' ovf'; inner = `<span style="max-width:${g.colX[c2] - g.colX[c] - 6}px;overflow:hidden;background:${(x0 && x0.fill) || '#fff'}">${inner}</span>`; }
    }
    let title = '';
    const mk = marks && marks.get(k);
    if (mk) {
      cls += ' d-' + mk.k;
      title = mk.k === 'a' ? ' title="新增"' : ` title="${esc((mk.k === 'r' ? '已清空 · 原值：' : '原值：') + mk.old)}"`;
    }
    return `<div class="${cls}" data-a="${addr(r, c)}" style="${css}"${title}>${inner}</div>`;
  }

  function textW(s) { let w = 0; for (let i = 0; i < s.length && w < 4000; i++) w += s.charCodeAt(i) > 0x2e80 ? 14.7 : 7.4; return w; }
  function vis() {
    const sh = sheet(), g = geo(sh);
    const VW = scroller.clientWidth, VH = scroller.clientHeight;
    const sl = scroller.scrollLeft, st = scroller.scrollTop;
    const FW = g.colX[sh.fc], FH = g.rowY[sh.fr];
    return { sh, g, VW, VH, sl, st, FW, FH, HW: g.HW };
  }
  function render() {
    const sh = sheet(); if (!sh) return;
    const V = vis(), g = V.g;
    view.style.width = V.VW + 'px'; view.style.height = V.VH + 'px';
    const mainW = Math.max(0, V.VW - V.HW - V.FW), mainH = Math.max(0, V.VH - HDR_H - V.FH);
    const place = (el, l, t, w, h) => { el.style.cssText = `left:${l}px;top:${t}px;width:${Math.max(0, w)}px;height:${Math.max(0, h)}px;display:${w > 0 && h > 0 ? 'block' : 'none'}`; };
    place(Q.corner, V.HW, HDR_H, V.FW, V.FH);
    place(Q.top, V.HW + V.FW, HDR_H, mainW, V.FH);
    place(Q.left, V.HW, HDR_H + V.FH, V.FW, mainH);
    place(Q.main, V.HW + V.FW, HDR_H + V.FH, mainW, mainH);
    place($('ui'), V.HW, HDR_H, V.VW - V.HW, V.VH - HDR_H);
    const x0 = V.FW + V.sl, y0 = V.FH + V.st;
    const cA = Math.max(sh.fc, bsearch(g.colX, g.nCols, x0)), cB = Math.min(g.nCols - 1, bsearch(g.colX, g.nCols, x0 + mainW));
    const rA = Math.max(sh.fr, bsearch(g.rowY, g.nRows, y0)), rB = Math.min(g.nRows - 1, bsearch(g.rowY, g.nRows, y0 + mainH));
    const html = (r0, r1, c0, c1, ox, oy) => { if (r1 < r0 || c1 < c0) return ''; const out = []; cellsHtml(sh, r0, r1, c0, c1, ox, oy, out); return out.join(''); };
    Q.main.innerHTML = html(rA, rB, cA, cB, x0, y0);
    Q.top.innerHTML = sh.fr ? html(0, sh.fr - 1, cA, cB, x0, 0) : '';
    Q.left.innerHTML = sh.fc ? html(rA, rB, 0, sh.fc - 1, 0, y0) : '';
    Q.corner.innerHTML = sh.fr && sh.fc ? html(0, sh.fr - 1, 0, sh.fc - 1, 0, 0) : '';
    // headers
    const sel = G.sel && G.sel.sheet === sh.name ? G.sel : null;
    const D = G.diff && G.diff.sheets.get(sh.name);
    const chgC = new Set(), chgR = new Set();
    if (D) for (const k of D.marks.keys()) { chgR.add(Math.floor(k / KEYM)); chgC.add(k % KEYM); }
    const ch = [], rh = [];
    const colCell = (c, left, fz) => {
      const w = g.colX[c + 1] - g.colX[c]; if (w <= 0) return;
      const on = sel && c >= sel.c0 && c <= sel.c1;
      ch.push(`<div class="${fz ? 'fz ' : ''}${on ? 'sel ' : ''}${chgC.has(c) ? 'chg' : ''}" data-c="${c}" style="left:${left}px;top:0;width:${w}px;height:${HDR_H}px">${colName(c)}</div>`);
    };
    for (let c = cA; c <= cB; c++) colCell(c, g.colX[c] - V.sl, false);
    for (let c = 0; c < sh.fc; c++) colCell(c, g.colX[c], true);
    const rowCell = (r, top, fz) => {
      const h = g.rowY[r + 1] - g.rowY[r]; if (h <= 0) return;
      const on = sel && r >= sel.r0 && r <= sel.r1;
      rh.push(`<div class="${fz ? 'fz ' : ''}${on ? 'sel ' : ''}${chgR.has(r) ? 'chg' : ''}" data-r="${r}" style="left:0;top:${top}px;width:${V.HW}px;height:${h}px">${r + 1}</div>`);
    };
    for (let r = rA; r <= rB; r++) rowCell(r, g.rowY[r] - V.st, false);
    for (let r = 0; r < sh.fr; r++) rowCell(r, g.rowY[r], true);
    const colHdr = $('col-hdr'), rowHdr = $('row-hdr'), cor = $('corner-hdr');
    colHdr.style.cssText = `left:${V.HW}px;top:0;width:${V.VW - V.HW}px;height:${HDR_H}px`;
    rowHdr.style.cssText = `left:0;top:${HDR_H}px;width:${V.HW}px;height:${V.VH - HDR_H}px`;
    cor.style.cssText = `width:${V.HW}px;height:${HDR_H}px`;
    colHdr.innerHTML = ch.join('');
    rowHdr.innerHTML = rh.join('');
    drawUI();
  }

  // sheet-coordinate rect -> rect in view coordinates (left/top relative to the whole view)
  function rectOf(r0, c0, r1, c1) {
    const V = vis(), g = V.g, sh = V.sh;
    const m0 = g.mergeAt.get(key(r0, c0)); if (m0 && r0 === r1 && c0 === c1) { r0 = m0.r0; c0 = m0.c0; r1 = m0.r1; c1 = m0.c1; }
    const sx = (c) => V.HW + g.colX[c] - (c >= sh.fc ? V.sl : 0);
    const sy = (r) => HDR_H + g.rowY[r] - (r >= sh.fr ? V.st : 0);
    const cc1 = Math.min(c1, g.nCols - 1), rr1 = Math.min(r1, g.nRows - 1);
    const x = sx(c0), y = sy(r0);
    return { x, y, w: sx(cc1) + (g.colX[cc1 + 1] - g.colX[cc1]) - x, h: sy(rr1) + (g.rowY[rr1 + 1] - g.rowY[rr1]) - y, V };
  }
  function drawUI() {
    const sh = sheet(); if (!sh) return;
    const ui = $('ui');
    const parts = [];
    const box = (cls, R, extra) => `<div class="${cls}" style="left:${R.x - R.V.HW}px;top:${R.y - HDR_H}px;width:${R.w}px;height:${R.h}px"${extra || ''}></div>`;
    // annotated ranges on this sheet
    const anns = annotationsFor(sh.name);
    anns.forEach((a) => parts.push(box('xg-annbox', rectOf(a.r0, a.c0, a.r1, a.c1))));
    if (G.nav && G.nav.sheet === sh.name) parts.push(box('xg-navbox', rectOf(G.nav.r, G.nav.c, G.nav.r, G.nav.c)));
    if (G.sel && G.sel.sheet === sh.name) {
      const s = G.sel;
      const r1 = s.kind === 'col' ? Math.min(s.r1, geo(sh).nRows - 1) : s.r1, c1 = s.kind === 'row' ? Math.min(s.c1, geo(sh).nCols - 1) : s.c1;
      const single = s.r0 === r1 && s.c0 === c1 || isOneMerge(sh, s);
      parts.push(box('xg-selbox' + (single ? ' single' : ''), rectOf(s.r0, s.c0, r1, c1)));
    }
    if (G.flash && G.flash.sheet === sh.name && Date.now() - G.flash.t < 1300) {
      parts.push(box('xg-flash hb-flash', rectOf(G.flash.r0, G.flash.c0, G.flash.r1, G.flash.c1)));
    }
    ui.innerHTML = parts.join('');
    // pins
    const pins = $('pins');
    const V = vis();
    const ph = [];
    anns.forEach((a) => {
      const R = rectOf(a.r0, a.c0, a.r1, a.c1);
      const px = R.x + R.w - 3, py = R.y + 3;
      if (px < V.HW || py < HDR_H || px > V.VW || py > V.VH) return;
      ph.push(`<div class="hb-pin" data-i="${a.i}" data-state="${esc(a.state || 'open')}" title="${esc(a.locator + (a.note ? ' · ' + a.note : ''))}" style="left:${px}px;top:${py}px"><span>${a.i + 1}</span></div>`);
    });
    pins.innerHTML = ph.join('');
  }
  function isOneMerge(sh, s) { const m = geo(sh).mergeAt.get(key(s.r0, s.c0)); return !!m && m.r0 === s.r0 && m.c0 === s.c0 && m.r1 === s.r1 && m.c1 === s.c1; }

  // ------------------------------------------------------------------------------------------- locators
  function parseLoc(loc) {
    const m = /^(?:'((?:[^']|'')+)'|([^!]+))!\$?([A-Z]*)\$?(\d*)(?::\$?([A-Z]*)\$?(\d*))?$/.exec(String(loc || '').trim());
    if (!m || (!m[3] && !m[4])) return null;
    const sheetName = m[1] != null ? m[1].replace(/''/g, "'") : m[2];
    const two = m[5] !== undefined;
    let kind, r0, r1, c0, c1;
    if (m[3] && m[4]) {
      c0 = colIndex(m[3]); r0 = +m[4] - 1;
      c1 = two && m[5] ? colIndex(m[5]) : c0; r1 = two && m[6] ? +m[6] - 1 : r0;
      kind = two ? 'range' : 'cell';
    } else if (m[3]) { kind = 'col'; c0 = colIndex(m[3]); c1 = two && m[5] ? colIndex(m[5]) : c0; r0 = 0; r1 = 1048575; }
    else { kind = 'row'; r0 = +m[4] - 1; r1 = two && m[6] ? +m[6] - 1 : r0; c0 = 0; c1 = 16383; }
    return { sheet: sheetName, r0: Math.min(r0, r1), c0: Math.min(c0, c1), r1: Math.max(r0, r1), c1: Math.max(c0, c1), kind };
  }
  function locOf(s) {
    const q = qname(s.sheet);
    if (s.kind === 'col') return `${q}!${colName(s.c0)}:${colName(s.c1)}`;
    if (s.kind === 'row') return `${q}!${s.r0 + 1}:${s.r1 + 1}`;
    if (s.r0 === s.r1 && s.c0 === s.c1) return `${q}!${addr(s.r0, s.c0)}`;
    const sh = sheet();
    if (sh && sh.name === s.sheet && isOneMerge(sh, s)) return `${q}!${addr(s.r0, s.c0)}`;
    return `${q}!${addr(s.r0, s.c0)}:${addr(s.r1, s.c1)}`;
  }
  function annotationsFor(name) {
    const out = [];
    (HBLens.annotations || []).forEach((a, i) => {
      let p = null;
      const an = a.anchor || {};
      if (an.sheet && an.cell) { const pc = parseLoc(qname(an.sheet) + '!' + an.cell); p = pc; }
      else if (an.sheet && an.range) p = parseLoc(qname(an.sheet) + '!' + an.range);
      if (!p) p = parseLoc(a.locator);
      if (!p || p.sheet !== name) return;
      const sh = sheet(), g = geo(sh);
      out.push({ i, locator: a.locator, note: a.note, state: a.state, r0: p.r0, c0: p.c0, r1: Math.min(p.r1, g.nRows - 1), c1: Math.min(p.c1, g.nCols - 1) });
    });
    return out;
  }

  // ------------------------------------------------------------------------------------------- interaction
  function report(s, viaKeyboard) {
    const sh = sheet(); if (!sh) return;
    const locator = locOf(s);
    let anchor, excerpt = '';
    const single = (s.r0 === s.r1 && s.c0 === s.c1) || isOneMerge(sh, s);
    if (single) {
      const k = key(s.r0, s.c0);
      anchor = { sheet: sh.name, cell: addr(s.r0, s.c0), row: s.r0 + 1, col: s.c0 + 1 };
      excerpt = display(G.book, sh, k, sh.cells.get(k));
    } else {
      const range = locator.slice(locator.lastIndexOf('!') + 1);
      anchor = { sheet: sh.name, range, r0: s.r0 + 1, c0: s.c0 + 1, r1: Math.min(s.r1, 1048575) + 1, c1: Math.min(s.c1, 16383) + 1, kind: s.kind };
      const vals = [];
      const r1 = Math.min(s.r1, sh.maxR), c1 = Math.min(s.c1, sh.maxC);
      outer: for (let r = s.r0; r <= r1; r++) for (let c = s.c0; c <= c1; c++) {
        const k = key(r, c), cell = sh.cells.get(k);
        if (nonEmpty(cell)) { vals.push(display(G.book, sh, k, cell)); if (vals.join(' ').length > 80) break outer; }
      }
      excerpt = vals.join(' · ').slice(0, 100);
    }
    if (viaKeyboard) HBLens.select({ locator, anchor, excerpt }); else HBLens.point({ locator, anchor, excerpt });
  }
  function hit(ev) {
    const sh = sheet(); if (!sh) return null;
    const V = vis(), g = V.g;
    const b = view.getBoundingClientRect();
    const vx = ev.clientX - b.left, vy = ev.clientY - b.top;
    let zone = 'cell';
    if (vx < V.HW && vy < HDR_H) zone = 'corner'; else if (vy < HDR_H) zone = 'col'; else if (vx < V.HW) zone = 'row';
    const sx = vx - V.HW, sy = vy - HDR_H;
    const x = sx < V.FW ? sx : sx + V.sl, y = sy < V.FH ? sy : sy + V.st;
    const c = Math.max(0, Math.min(g.nCols - 1, bsearch(g.colX, g.nCols, Math.max(0, x))));
    const r = Math.max(0, Math.min(g.nRows - 1, bsearch(g.rowY, g.nRows, Math.max(0, y))));
    return { zone, r, c };
  }
  function normSel(a, b, kind) {
    const sh = sheet();
    const s = { sheet: sh.name, kind: kind || 'range', r0: Math.min(a.r, b.r), c0: Math.min(a.c, b.c), r1: Math.max(a.r, b.r), c1: Math.max(a.c, b.c), ar: a.r, ac: a.c };
    if (s.kind === 'col') { s.r0 = 0; s.r1 = 1048575; }
    if (s.kind === 'row') { s.c0 = 0; s.c1 = 16383; }
    if (s.kind === 'range') { // grow to cover merges touched
      const g = geo(sh);
      let grown = true;
      while (grown) {
        grown = false;
        for (const m of sh.merges) {
          if (m.r1 < s.r0 || m.r0 > s.r1 || m.c1 < s.c0 || m.c0 > s.c1) continue;
          if (m.r0 < s.r0) { s.r0 = m.r0; grown = true; } if (m.c0 < s.c0) { s.c0 = m.c0; grown = true; }
          if (m.r1 > s.r1) { s.r1 = m.r1; grown = true; } if (m.c1 > s.c1) { s.c1 = m.c1; grown = true; }
        }
      }
      void g;
      if (s.r0 === s.r1 && s.c0 === s.c1) s.kind = 'cell';
    }
    return s;
  }
  function setSel(s, quiet) {
    G.sel = s;
    G.nav = null;
    updateFormulaBar();
    schedule();
    if (!quiet) saveState();
  }
  view.addEventListener('pointerdown', (ev) => {
    if (ev.button !== 0 || ev.target.closest('.hb-pin')) return;
    const h = hit(ev); if (!h) return;
    view.setPointerCapture(ev.pointerId);
    if (h.zone === 'corner') { G.drag = null; setSel(normSel({ r: 0, c: 0 }, { r: sheet().maxR, c: sheet().maxC })); return; }
    G.drag = { zone: h.zone, start: h, moved: false };
    const kind = h.zone === 'col' ? 'col' : h.zone === 'row' ? 'row' : 'range';
    setSel(normSel(h, h, kind), true);
  });
  view.addEventListener('pointermove', (ev) => {
    if (!G.drag || !(ev.buttons & 1)) return;
    const h = hit(ev); if (!h) return;
    const d = G.drag;
    if (h.r !== d.start.r || h.c !== d.start.c) d.moved = true;
    const kind = d.zone === 'col' ? 'col' : d.zone === 'row' ? 'row' : 'range';
    const s = normSel(d.start, h, kind); s.ar = d.start.r; s.ac = d.start.c;
    G.sel = s; updateFormulaBar(); schedule();
  });
  view.addEventListener('pointerup', (ev) => {
    const d = G.drag; G.drag = null;
    if (!d) { if (G.sel) report(G.sel); return; }
    try { view.releasePointerCapture(ev.pointerId); } catch (e) { /* not captured */ }
    if (G.sel) { saveState(); report(G.sel); }
  });
  view.addEventListener('wheel', (ev) => {
    ev.preventDefault();
    const k = ev.deltaMode === 1 ? 20 : ev.deltaMode === 2 ? scroller.clientHeight : 1;
    if (ev.shiftKey && !ev.deltaX) scroller.scrollLeft += ev.deltaY * k; else { scroller.scrollTop += ev.deltaY * k; scroller.scrollLeft += ev.deltaX * k; }
  }, { passive: false });
  view.addEventListener('click', (ev) => {
    const p = ev.target.closest('.hb-pin');
    if (p) { const a = (HBLens.annotations || [])[+p.dataset.i]; if (a) focus({ locator: a.locator, anchor: a.anchor }); }
  });
  scroller.addEventListener('scroll', () => { schedule(); saveState(); }, { passive: true });
  new ResizeObserver(() => schedule()).observe($('grid'));

  document.addEventListener('keydown', (ev) => {
    if (ev.key === 'F8') { ev.preventDefault(); gotoChange(ev.shiftKey ? -1 : 1); return; }
    const sh = sheet(); if (!sh || !G.sel) return;
    const d = { ArrowUp: [-1, 0], ArrowDown: [1, 0], ArrowLeft: [0, -1], ArrowRight: [0, 1], Enter: [1, 0], Tab: [0, 1] }[ev.key];
    if (!d) return;
    ev.preventDefault();
    const g = geo(sh);
    let r = G.sel.ar ?? G.sel.r0, c = G.sel.ac ?? G.sel.c0;
    const m = g.mergeAt.get(key(r, c));
    if (m) { if (d[0] > 0) r = m.r1; if (d[1] > 0) c = m.c1; }
    r = Math.max(0, Math.min(g.nRows - 1, r + d[0])); c = Math.max(0, Math.min(g.nCols - 1, c + d[1]));
    const s = normSel({ r, c }, { r, c }); s.ar = r; s.ac = c;
    const m2 = g.mergeAt.get(key(r, c)); if (m2) { s.r0 = m2.r0; s.c0 = m2.c0; s.r1 = m2.r1; s.c1 = m2.c1; }
    setSel(s);
    scrollIntoView(s.r0, s.c0, s.r1, s.c1);
    clearTimeout(G.kbT); G.kbT = setTimeout(() => report(G.sel, true), 250);
  });

  function scrollIntoView(r0, c0, r1, c1) {
    const V = vis(), g = V.g, sh = V.sh;
    const mainW = V.VW - V.HW - V.FW, mainH = V.VH - HDR_H - V.FH;
    if (c0 >= sh.fc) {
      const x0 = g.colX[c0] - V.FW, x1 = g.colX[Math.min(c1, g.nCols - 1) + 1] - V.FW;
      if (x0 < V.sl) scroller.scrollLeft = x0; else if (x1 > V.sl + mainW) scroller.scrollLeft = Math.min(x0, x1 - mainW);
    }
    if (r0 >= sh.fr) {
      const y0 = g.rowY[r0] - V.FH, y1 = g.rowY[Math.min(r1, g.nRows - 1) + 1] - V.FH;
      if (y0 < V.st) scroller.scrollTop = Math.max(0, y0 - 20); else if (y1 > V.st + mainH) scroller.scrollTop = Math.min(y0 - 20, y1 - mainH + 20);
    }
  }

  // ------------------------------------------------------------------------------------------- formula bar, tabs, toolbar
  function updateFormulaBar() {
    const sh = sheet(), s = G.sel;
    const nb = $('namebox'), fm = $('formula'), fv = $('fval');
    if (!sh || !s || s.sheet !== sh.name) { nb.value = ''; fm.textContent = ''; fv.textContent = ''; return; }
    const loc = locOf(s);
    nb.value = loc.slice(loc.lastIndexOf('!') + 1);
    const single = (s.r0 === s.r1 && s.c0 === s.c1) || isOneMerge(sh, s);
    if (!single) {
      let n = 0, sum = 0, cnt = 0;
      const r1 = Math.min(s.r1, sh.maxR), c1 = Math.min(s.c1, sh.maxC);
      for (let r = s.r0; r <= r1; r++) for (let c = s.c0; c <= c1; c++) { const v = rawVal(sh.cells.get(key(r, c))); if (v != null && v !== '') { n++; if (typeof v === 'number') { sum += v; cnt++; } } }
      fm.textContent = '';
      fv.innerHTML = `计数 ${n}` + (cnt ? ` · 求和 ${+sum.toFixed(6)} · 平均 ${+(sum / cnt).toFixed(4)}` : '');
      return;
    }
    const k = key(s.r0, s.c0), cell = sh.cells.get(k);
    const mk = G.diff && G.diff.sheets.get(sh.name) && G.diff.sheets.get(sh.name).marks.get(k);
    const fchg = mk && mk.oldF && (!cell || !cell.f || mk.oldF !== '=' + cell.f);
    const was = mk && mk.k !== 'a'
      ? `<span class="was" title="${esc(mk.old)}">${mk.k === 'r' ? '已清空，' : ''}原值：${esc(mk.oldD)}${fchg ? ' · 公式已改' : ''}</span>`
      : (mk ? '<span class="was" style="color:var(--hb-added)">新增</span>' : '');
    if (cell && cell.f) {
      fm.innerHTML = '=' + esc(cell.f).replace(/([A-Z][A-Z0-9.]*)\(/g, '<span class="fn">$1</span>(');
      const computed = cell.v === undefined || cell.v === null;
      fv.innerHTML = `→ ${esc(display(G.book, sh, k, cell))}${computed && cell.ev !== undefined ? '（插件计算）' : ''}` + was;
    } else {
      const v = cell ? cell.v : '';
      fm.textContent = v == null ? '' : typeof v === 'boolean' ? (v ? 'TRUE' : 'FALSE') : String(v);
      fv.innerHTML = cell && typeof v === 'number' && cell.w && cell.w !== String(v) ? `显示为 ${esc(cell.w)}` + was : was;
    }
  }

  function renderTabs() {
    const tabs = $('tabs');
    const parts = [];
    const pinCount = {};
    (HBLens.annotations || []).forEach((a) => { const p = (a.anchor && a.anchor.sheet) || (parseLoc(a.locator) || {}).sheet; if (p) pinCount[p] = (pinCount[p] || 0) + 1; });
    G.book.sheets.forEach((sh, i) => {
      if (sh.hidden) return;
      const S = G.diff && G.diff.sheets.get(sh.name);
      const n = S ? S.a + S.c + S.r : 0;
      let badge = '';
      if (S && S.isNew && G.prev) badge = `<span class="b new" title="上一版本没有此工作表">新</span>`;
      else if (n) badge = `<span class="b" title="新增 ${S.a} · 修改 ${S.c} · 清空 ${S.r}">${n}</span>`;
      const pc = pinCount[sh.name] ? `<span class="p" title="批注">${pinCount[sh.name]}</span>` : '';
      parts.push(`<div class="xg-tab${i === G.si ? ' on' : ''}" data-i="${i}">${esc(sh.name)}${badge}${pc}</div>`);
    });
    if (G.diff) G.diff.removedSheets.forEach((r) => parts.push(`<div class="xg-tab gone" title="此工作表在本版本中被删除（原有 ${r.cells} 个非空单元格）">${esc(r.name)}<span class="b del">删</span></div>`));
    tabs.innerHTML = parts.join('');
  }
  $('tabs').addEventListener('click', (ev) => {
    const t = ev.target.closest('.xg-tab'); if (!t || t.classList.contains('gone')) return;
    switchSheet(+t.dataset.i);
    saveState();
  });
  function switchSheet(i, keepScroll) {
    if (!G.book || i < 0 || i >= G.book.sheets.length) return;
    const cur = sheet();
    if (cur && G.si !== i) G.perSheet.set(cur.name, { st: scroller.scrollTop, sl: scroller.scrollLeft, sel: G.sel && G.sel.sheet === cur.name ? G.sel : null });
    const changed = G.si !== i;
    G.si = i;
    layoutSizer();
    if (changed && !keepScroll) {
      const ps = G.perSheet.get(sheet().name);
      scroller.scrollTop = ps ? ps.st : 0; scroller.scrollLeft = ps ? ps.sl : 0;
      G.sel = ps && ps.sel ? ps.sel : { sheet: sheet().name, kind: 'cell', r0: 0, c0: 0, r1: 0, c1: 0, ar: 0, ac: 0 };
    }
    renderTabs();
    updateFormulaBar();
    updateDims();
    render();
  }
  function updateDims() {
    const sh = sheet(); if (!sh) return;
    const vis = G.book.sheets.filter((s) => !s.hidden).length;
    $('dims').textContent = `${G.book.kind === 'csv' ? 'CSV' : vis + ' 个工作表'} · ${sh.maxR + 1} 行 × ${sh.maxC + 1} 列` + (sh.fr || sh.fc ? ` · 冻结 ${sh.fr ? sh.fr + ' 行' : ''}${sh.fr && sh.fc ? ' ' : ''}${sh.fc ? sh.fc + ' 列' : ''}` : '');
  }
  function updateToolbar() {
    const D = G.diff;
    const chg = $('chg');
    if (D && G.prev) {
      chg.style.display = '';
      chg.innerHTML = `<span class="a">＋${D.added}</span><span class="c">～${D.changed}</span><span class="r">－${D.removed}</span>`;
    } else {
      chg.style.display = '';
      chg.innerHTML = '<span class="lt-muted" style="font-weight:400">无上一版本</span>';
    }
    const has = !!(D && D.list.length);
    $('prev-chg').disabled = !has; $('next-chg').disabled = !has;
  }
  function gotoChange(dir) {
    const D = G.diff; if (!D || !D.list.length) return;
    G.chIdx = G.chIdx < 0 ? (dir > 0 ? 0 : D.list.length - 1) : (G.chIdx + dir + D.list.length) % D.list.length;
    const it = D.list[G.chIdx];
    if (it.si !== G.si) switchSheet(it.si);
    const s = normSel({ r: it.r, c: it.c }, { r: it.r, c: it.c }); s.ar = it.r; s.ac = it.c;
    setSel(s);
    G.nav = { sheet: it.sheet, r: it.r, c: it.c };
    scrollIntoView(it.r, it.c, it.r, it.c);
    $('next-chg').title = `下一处变动 (F8) · ${G.chIdx + 1}/${D.list.length}`;
    $('prev-chg').title = `上一处变动 (Shift+F8) · ${G.chIdx + 1}/${D.list.length}`;
    schedule();
  }
  $('prev-chg').onclick = () => gotoChange(-1);
  $('next-chg').onclick = () => gotoChange(1);

  function saveState() {
    const sh = sheet(); if (!sh) return;
    const s = G.sel;
    HBLens.setState({ sheet: sh.name, scrollTop: Math.round(scroller.scrollTop), scrollLeft: Math.round(scroller.scrollLeft), sel: s && s.sheet === sh.name ? locOf(s) : null });
  }

  function focus(m) {
    if (!G.book) return;
    let p = null;
    const an = m.anchor || {};
    if (an.sheet && (an.cell || an.range)) p = parseLoc(qname(an.sheet) + '!' + (an.cell || an.range));
    if (!p) p = parseLoc(m.locator);
    if (!p) return;
    const i = G.book.sheets.findIndex((s) => s.name === p.sheet);
    if (i < 0) return;
    if (i !== G.si) switchSheet(i);
    const g = geo(sheet());
    const s = normSel({ r: p.r0, c: p.c0 }, { r: Math.min(p.r1, g.nRows - 1), c: Math.min(p.c1, g.nCols - 1) }, p.kind === 'col' || p.kind === 'row' ? p.kind : 'range');
    setSel(s);
    scrollIntoView(s.r0, s.c0, Math.min(s.r1, g.nRows - 1), Math.min(s.c1, g.nCols - 1));
    G.flash = { sheet: sheet().name, r0: s.r0, c0: s.c0, r1: Math.min(s.r1, g.nRows - 1), c1: Math.min(s.c1, g.nCols - 1), t: Date.now() };
    schedule();
    setTimeout(() => { G.flash = null; schedule(); }, 1350);
  }

  // ------------------------------------------------------------------------------------------- protocol
  HBLens.onLoad(async (msg) => {
    const seq = ++G.seq;
    const t0 = performance.now();
    const name = (msg.target && (msg.target.name || msg.target.path)) || 'workbook.xlsx';
    $('title').textContent = name;
    $('title').title = (msg.target && msg.target.path) || name;
    $('step').textContent = msg.step && msg.step.n != null ? `第 ${msg.step.n} 步${msg.step.label ? ' · ' + msg.step.label : ''}` : '';
    if (!G.book) showMsg('正在解析 ' + name + ' …');
    const [buf, pbuf] = await Promise.all([
      HBLens.fetchBytes(msg.target.url),
      msg.prev && msg.prev.url ? HBLens.fetchBytes(msg.prev.url).catch((e) => { console.warn('[xlsx-grid] prev not readable:', e); return null; }) : null,
    ]);
    let book;
    try { book = await parseBook(buf, name); } catch (e) {
      if (seq === G.seq) { showMsg('无法解析此表格文件：' + (e && e.message || e)); G.book = null; }
      throw new Error('无法解析 ' + name + '：' + (e && e.message || e));
    }
    let prev = null;
    if (pbuf) { try { prev = await parseBook(pbuf, name); } catch (e) { console.warn('[xlsx-grid] prev not parseable:', e); } }
    if (seq !== G.seq) return null;
    const t1 = performance.now();
    const oldSheet = sheet() ? sheet().name : null;
    const first = !G.book;
    const keep = first ? null : { st: scroller.scrollTop, sl: scroller.scrollLeft, sel: G.sel };
    if (!first && oldSheet) G.perSheet.set(oldSheet, { st: scroller.scrollTop, sl: scroller.scrollLeft, sel: G.sel && G.sel.sheet === oldSheet ? G.sel : null });
    G.book = book; G.prev = prev;
    G.diff = diffBooks(book, prev);
    G.chIdx = -1; G.nav = null;
    // choose sheet: remembered view state > sheet shown before > workbook's active tab
    const st = first && msg.state && typeof msg.state === 'object' ? msg.state : null;
    let want = st ? st.sheet : oldSheet;
    let si = book.sheets.findIndex((s) => s.name === want);
    if (si < 0) si = Math.min(book.activeTab || 0, book.sheets.length - 1);
    if (si < 0) si = 0;
    while (book.sheets[si] && book.sheets[si].hidden && si < book.sheets.length - 1) si++;
    G.si = si;
    showMsg(book.sheets.length ? '' : '此工作簿没有工作表');
    layoutSizer();
    const sh = sheet();
    if (st) {
      scroller.scrollTop = st.scrollTop || 0; scroller.scrollLeft = st.scrollLeft || 0;
      const p = st.sel ? parseLoc(st.sel) : null;
      G.sel = p && p.sheet === sh.name ? Object.assign(normSel({ r: p.r0, c: p.c0 }, { r: Math.min(p.r1, geo(sh).nRows - 1), c: Math.min(p.c1, geo(sh).nCols - 1) }, p.kind === 'col' || p.kind === 'row' ? p.kind : 'range')) : null;
    } else if (keep && sh && sh.name === oldSheet) {
      scroller.scrollTop = keep.st; scroller.scrollLeft = keep.sl;
      G.sel = keep.sel;
    } else if (sh) {
      const ps = G.perSheet.get(sh.name);
      scroller.scrollTop = ps ? ps.st : 0; scroller.scrollLeft = ps ? ps.sl : 0;
      G.sel = ps ? ps.sel : null;
    }
    if (sh && !G.sel) G.sel = { sheet: sh.name, kind: 'cell', r0: sh.fr, c0: sh.fc, r1: sh.fr, c1: sh.fc, ar: sh.fr, ac: sh.fc };
    updateToolbar();
    renderTabs();
    updateFormulaBar();
    updateDims();
    render();
    let cells = 0, formulas = 0;
    book.sheets.forEach((s) => { for (const c of s.cells.values()) { if (nonEmpty(c)) cells++; if (c.f) formulas++; } });
    const perSheet = {};
    G.diff.sheets.forEach((S, n) => { if (S.a + S.c + S.r) perSheet[n] = { added: S.a, changed: S.c, removed: S.r, isNew: !!(S.isNew && prev) }; });
    return {
      kind: book.kind, sheets: book.sheets.filter((s) => !s.hidden).length, sheetNames: book.sheets.map((s) => s.name), sheet: sh ? sh.name : null,
      cells, formulas, evaluated: book.evaluated || 0, rows: sh ? sh.maxR + 1 : 0, cols: sh ? sh.maxC + 1 : 0,
      changes: { added: G.diff.added, changed: G.diff.changed, removed: G.diff.removed },
      sheetChanges: perSheet, newSheets: prev ? G.diff ? Array.from(G.diff.sheets).filter(([, S]) => S.isNew).map(([n]) => n) : [] : [],
      removedSheets: G.diff.removedSheets.map((r) => r.name), parseMs: Math.round(t1 - t0), renderMs: Math.round(performance.now() - t1),
    };
  });
  window.__xgDebug = { render: () => render(), state: G }; // diagnostics (perf measurement from the dev host)
  HBLens.onAnnotations(() => { if (G.book) { renderTabs(); drawUI(); } });
  HBLens.onFocus((m) => focus(m));
  HBLens.onMode(() => { /* cursor handled by :root[data-annotate]; clicks route through HBLens.point */ });
})();
