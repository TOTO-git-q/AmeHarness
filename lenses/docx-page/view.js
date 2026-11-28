/* docx-page — Word documents as real A4 pages.
 * docx-preview does the OOXML -> HTML rendering; this lens adds what a reviewer needs on top of it:
 *   - its own pagination (docx-preview only breaks at explicit breaks), PAGE fields in headers/footers
 *   - stable block numbering: p[n] = n-th body paragraph (1-based, empty ones included, document order);
 *     tables tbl[k], rows tbl[k]/r[i], cells tbl[k]/r[i]/c[j] (j = j-th cell element in that row)
 *   - diff against the previous version: block-level sequence alignment (Myers on normalised text), similar
 *     neighbours paired as modifications with word-level marks, deletions kept as expandable red markers
 *   - click / select -> locator, pins, focus, outline, zoom, page indicator; hot refresh keeps the scroll position.
 */
(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const root = document.querySelector('.lt-root');
  const S = { zoom: 'fit', outline: true, nav: -1 };
  let D = null;          // {blocks, wrapper, pages, navEls, headings, ...}
  let loadToken = 0;
  let curStyle = null;   // <div> holding docx-preview <style> elements of the shown document

  const esc = (s) => s.replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const norm = (s) => s.replace(/[\s ​]+/g, ' ').trim();
  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
  const fmt2 = (v) => (Math.round(v * 100) / 100).toFixed(2);
  function bust(url, n) { return url + (url.includes('?') ? '&' : '?') + 'hbstep=' + encodeURIComponent(n == null ? Date.now() : n); }
  function showMsg(t) { $('msg').hidden = !t; $('msg').textContent = t || ''; }
  const nextFrame = () => new Promise((r) => requestAnimationFrame(() => r()));

  // ---------------------------------------------------------------------------------------------- render
  const OPTS = {
    inWrapper: true, breakPages: true, ignoreLastRenderedPageBreak: true, experimental: true,
    renderHeaders: true, renderFooters: true, renderFootnotes: true, renderEndnotes: true, useBase64URL: false,
    ignoreWidth: false, ignoreHeight: false, ignoreFonts: false, trimXmlDeclaration: true,
  };
  async function renderDocx(buf, host, className) {
    host.innerHTML = '';
    const styles = document.createElement('div');
    styles.className = 'dp-styles';
    document.body.appendChild(styles);
    try {
      await docx.renderAsync(buf, host, styles, Object.assign({}, OPTS, { className }));
    } catch (e) {
      styles.remove();
      throw new Error('docx 解析失败：' + ((e && e.message) || e));
    }
    const wrapper = host.querySelector('.docx-wrapper') || host.firstElementChild;
    if (!wrapper) { styles.remove(); throw new Error('文档没有可显示的内容'); }
    return { wrapper, styles };
  }

  /** Body blocks in document order: [{kind:'p'|'row', el, text, key, p?, tbl?, r?, cells?}] (+ numbering attributes). */
  function collectBlocks(wrapper, mark) {
    const blocks = [];
    let pN = 0, tN = 0;
    const articles = wrapper.querySelectorAll('section > article');
    const walk = (node) => {
      for (const el of node.children) {
        if (el.tagName === 'P') {
          pN++;
          const text = el.textContent;
          const img = el.querySelector('img, svg, canvas') ? '[图]' : '';
          if (mark) el.setAttribute('data-hb-loc', `p[${pN}]`);
          blocks.push({ kind: 'p', el, p: pN, text, key: 'p:' + norm(text) + img });
        } else if (el.tagName === 'TABLE') {
          tN++;
          if (mark) el.setAttribute('data-hb-tbl', tN);
          let rN = 0;
          for (const tr of el.querySelectorAll(':scope > tbody > tr, :scope > thead > tr, :scope > tr')) {
            rN++;
            const cells = [...tr.children].filter((c) => c.tagName === 'TD' || c.tagName === 'TH');
            cells.forEach((td, j) => { if (mark) td.setAttribute('data-hb-loc', `tbl[${tN}]/r[${rN}]/c[${j + 1}]`); });
            if (mark) tr.setAttribute('data-hb-row', `tbl[${tN}]/r[${rN}]`);
            const texts = cells.map((c) => norm(c.textContent));
            blocks.push({ kind: 'row', el: tr, table: el, tbl: tN, r: rN, cells, texts, text: texts.join(' | '), key: 'r:' + texts.join('␟') });
          }
        } else if (el.children.length && !/^(STYLE|SCRIPT)$/.test(el.tagName)) {
          walk(el); // containers (columns, sdt wrappers, ...)
        }
      }
    };
    articles.forEach(walk);
    return { blocks, paragraphs: pN, tables: tN };
  }

  // ---------------------------------------------------------------------------------------------- diff helpers
  function myers(A, B) {
    let s = 0;
    while (s < A.length && s < B.length && A[s] === B[s]) s++;
    let ea = A.length, eb = B.length;
    while (ea > s && eb > s && A[ea - 1] === B[eb - 1]) { ea--; eb--; }
    const a = A.slice(s, ea), b = B.slice(s, eb), N = a.length, M = b.length, MAX = N + M;
    const ops = [];
    for (let i = 0; i < s; i++) ops.push({ t: 'eq', a: i, b: i });
    const mid = [];
    if (!N) for (let j = 0; j < M; j++) mid.push({ t: 'add', b: s + j });
    else if (!M) for (let i = 0; i < N; i++) mid.push({ t: 'del', a: s + i });
    else {
      const off = MAX + 1, V = new Int32Array(2 * MAX + 3), trace = [];
      let found = false;
      for (let d = 0; d <= MAX && !found && d <= 2500; d++) {
        trace.push(V.slice(off - d - 1, off + d + 2));
        for (let k = -d; k <= d; k += 2) {
          let x = k === -d || (k !== d && V[off + k - 1] < V[off + k + 1]) ? V[off + k + 1] : V[off + k - 1] + 1;
          let y = x - k;
          while (x < N && y < M && a[x] === b[y]) { x++; y++; }
          V[off + k] = x;
          if (x >= N && y >= M) { found = true; break; }
        }
      }
      if (!found) {
        for (let i = 0; i < N; i++) mid.push({ t: 'del', a: s + i });
        for (let j = 0; j < M; j++) mid.push({ t: 'add', b: s + j });
      } else {
        let x = N, y = M;
        for (let d = trace.length - 1; d >= 0; d--) {
          const v = trace[d], o = d + 1, k = x - y, get = (kk) => v[o + kk];
          const pk = k === -d || (k !== d && get(k - 1) < get(k + 1)) ? k + 1 : k - 1;
          const px = d === 0 ? 0 : get(pk), py = px - pk;
          while (x > px && y > py) { mid.push({ t: 'eq', a: s + x - 1, b: s + y - 1 }); x--; y--; }
          if (d > 0) mid.push(x === px ? { t: 'add', b: s + y - 1 } : { t: 'del', a: s + x - 1 });
          x = px; y = py;
        }
        mid.reverse();
      }
    }
    ops.push(...mid);
    for (let i = 0; i < A.length - ea; i++) ops.push({ t: 'eq', a: ea + i, b: eb + i });
    return ops;
  }
  const WORD_RE = /[㐀-鿿豈-﫿　-〿＀-￯]|[A-Za-z0-9_.,%]+|\s+|[^\sA-Za-z0-9_]/g;
  /** token LCS -> {adds:[[s,e]] in new text, dels:[{at, text}] (at = offset in new text), sim} */
  function wordDiff(x, y) {
    const A = x.match(WORD_RE) || [], B = y.match(WORD_RE) || [];
    const n = A.length, m = B.length;
    if (n * m > 250000) return null;
    const L = Array.from({ length: n + 1 }, () => new Uint16Array(m + 1));
    for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) L[i][j] = A[i] === B[j] ? L[i + 1][j + 1] + 1 : Math.max(L[i + 1][j], L[i][j + 1]);
    const adds = [], dels = [];
    let i = 0, j = 0, pb = 0, same = 0;
    while (i < n || j < m) {
      if (i < n && j < m && A[i] === B[j]) { if (A[i].trim()) same += A[i].length; pb += B[j].length; i++; j++; }
      else if (j < m && (i >= n || L[i][j + 1] >= L[i + 1][j])) {
        const l = adds[adds.length - 1];
        if (l && l[1] === pb) l[1] += B[j].length; else adds.push([pb, pb + B[j].length]);
        pb += B[j].length; j++;
      } else {
        const l = dels[dels.length - 1];
        if (l && l.at === pb) l.text += A[i]; else dels.push({ at: pb, text: A[i] });
        i++;
      }
    }
    const ta = x.replace(/\s/g, '').length, tb = y.replace(/\s/g, '').length;
    return { adds: adds.filter(([s, e]) => y.slice(s, e).trim()), dels: dels.filter((d) => d.text.trim()), sim: (2 * same) / Math.max(1, ta + tb) };
  }
  /** Wrap [start,end) character ranges of el's text in <ins>, then insert <del> nodes (offsets = el.textContent). */
  function markWords(el, wd) {
    const textNodes = () => {
      const out = [], w = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
      let pos = 0, n;
      while ((n = w.nextNode())) { out.push({ n, s: pos, e: pos + n.nodeValue.length }); pos += n.nodeValue.length; }
      return out;
    };
    for (const [s, e] of wd.adds.slice().reverse()) {
      for (const t of textNodes().reverse()) {
        const a = Math.max(s, t.s), b = Math.min(e, t.e);
        if (a >= b) continue;
        let node = t.n;
        if (b < t.e) node.splitText(b - t.s);
        if (a > t.s) node = node.splitText(a - t.s);
        const ins = document.createElement('ins');
        ins.className = 'hb-wins';
        node.parentNode.insertBefore(ins, node);
        ins.appendChild(node);
      }
    }
    for (const d of wd.dels.slice().reverse()) {
      const nodes = textNodes();
      const t = nodes.find((q) => d.at >= q.s && d.at < q.e) || nodes[nodes.length - 1];
      const del = document.createElement('del');
      del.className = 'hb-wdel';
      del.textContent = d.text;
      if (!t) { el.appendChild(del); continue; }
      const parent = t.n.parentNode.closest && t.n.parentNode.closest('ins.hb-wins') ? t.n.parentNode.closest('ins.hb-wins') : null;
      if (d.at >= t.e) t.n.parentNode.insertBefore(del, t.n.nextSibling);
      else if (d.at === t.s) (parent || t.n).parentNode.insertBefore(del, parent || t.n);
      else { const rest = t.n.splitText(d.at - t.s); rest.parentNode.insertBefore(del, rest); }
    }
  }

  /** Compare block sequences, decorate the current DOM, return change counts and navigation targets. */
  function diffAndDecorate(cur, prev) {
    const ops = myers(prev.map((b) => b.key), cur.map((b) => b.key));
    const ch = { added: 0, changed: 0, removed: 0 };
    const marks = []; // {el, kind}
    let i = 0;
    while (i < ops.length) {
      if (ops[i].t === 'eq') { i++; continue; }
      const dels = [], adds = [];
      while (i < ops.length && ops[i].t !== 'eq') { (ops[i].t === 'del' ? dels : adds).push(ops[i]); i++; }
      const nextEq = i < ops.length ? cur[ops[i].b] : null;
      // pair each deletion with a similar addition of the same kind (in order, small look-ahead)
      const paired = new Set(), pairedAdd = new Set();
      let from = 0;
      dels.forEach((d, di) => {
        const pb = prev[d.a];
        for (let k = from; k < adds.length && k < from + 4; k++) {
          const cb = cur[adds[k].b];
          if (cb.kind !== pb.kind) continue;
          let sim;
          if (cb.kind === 'row') {
            const same = cb.texts.filter((t, j) => t === pb.texts[j]).length;
            sim = same / Math.max(cb.texts.length, pb.texts.length, 1);
            if (sim >= 0.34) {
              cb.cells.forEach((td, j) => { if (norm(td.textContent) !== (pb.texts[j] || '')) { td.classList.add('hb-chg'); td.title = '原文：' + (pb.texts[j] || '（空）'); } });
              cb.el.classList.add('hb-chg');
            }
          } else {
            const wd = wordDiff(pb.text, cb.text);
            sim = wd ? wd.sim : 0;
            if (sim >= 0.4) { cb.el.classList.add('hb-chg'); markWords(cb.el, wd); cb.el.title = '修改前：' + norm(pb.text).slice(0, 300); }
          }
          if (sim >= (cb.kind === 'row' ? 0.34 : 0.4)) { paired.add(di); pairedAdd.add(k); from = k + 1; ch.changed++; marks.push({ el: cb.el, kind: 'c' }); break; }
        }
      });
      adds.forEach((a, k) => {
        if (pairedAdd.has(k)) return;
        const cb = cur[a.b];
        cb.el.classList.add('hb-add');
        ch.added++;
        marks.push({ el: cb.el, kind: 'a' });
      });
      const gone = dels.filter((d, di) => !paired.has(di)).map((d) => prev[d.a]);
      if (gone.length) {
        ch.removed += gone.length;
        const lastAdd = adds.length ? cur[adds[adds.length - 1].b] : null;
        const before = (i < ops.length ? nextEq : null);
        const m = deletionMarker(gone, before, lastAdd || (ops.slice(0, i).reverse().find((o) => o.t === 'eq') ? cur[ops.slice(0, i).reverse().find((o) => o.t === 'eq').b] : null));
        if (m) marks.push({ el: m, kind: 'r' });
      }
    }
    // document order for navigation
    marks.sort((x, y) => (x.el.compareDocumentPosition(y.el) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1));
    return { ch, marks };
  }

  function deletionMarker(gone, nextBlock, prevBlock) {
    const rows = gone.filter((g) => g.kind === 'row'), paras = gone.filter((g) => g.kind === 'p');
    const mk = document.createElement('div');
    mk.className = 'hb-delmark';
    const first = norm(gone[0].text).slice(0, 40) || '（空段落）';
    mk.innerHTML = `<b>－ 已删除 ${paras.length ? paras.length + ' 段' : ''}${paras.length && rows.length ? '、' : ''}${rows.length ? rows.length + ' 行' : ''}</b>：「${esc(first)}${norm(gone[0].text).length > 40 ? '…' : ''}」 <span style="opacity:.7">点击展开</span><div class="dp-delbody"></div>`;
    const body = mk.querySelector('.dp-delbody');
    let tbl = null;
    for (const g of gone) {
      if (g.kind === 'p') { body.appendChild(g.el.cloneNode(true)); tbl = null; }
      else {
        if (!tbl) { tbl = document.createElement('table'); tbl.style.borderCollapse = 'collapse'; tbl.style.width = '100%'; body.appendChild(tbl); }
        tbl.appendChild(g.el.cloneNode(true));
      }
    }
    body.querySelectorAll('[data-hb-loc],[data-hb-row],[data-hb-tbl]').forEach((e) => { e.removeAttribute('data-hb-loc'); e.removeAttribute('data-hb-row'); e.removeAttribute('data-hb-tbl'); });
    mk.addEventListener('click', (e) => { if (!e.target.closest('.dp-delbody')) { mk.classList.toggle('open'); drawPins(); } });
    // rows removed inside a table that still exists -> marker row in that table
    const rowHost = (b) => b && b.kind === 'row' ? b : null;
    if (rows.length && !paras.length && (rowHost(nextBlock) || rowHost(prevBlock))) {
      const ref = rowHost(nextBlock) || rowHost(prevBlock);
      const tr = document.createElement('tr');
      tr.className = 'hb-delrow';
      const td = document.createElement('td');
      let cols = 1;
      for (const r of ref.table.rows) cols = Math.max(cols, [...r.cells].reduce((n, c) => n + (c.colSpan || 1), 0));
      td.colSpan = cols;
      td.appendChild(mk);
      tr.appendChild(td);
      if (ref === rowHost(nextBlock)) ref.el.parentNode.insertBefore(tr, ref.el);
      else ref.el.parentNode.insertBefore(tr, ref.el.nextSibling);
      return tr;
    }
    const top = (b) => (b.kind === 'row' ? b.table : b.el);
    if (nextBlock) top(nextBlock).parentNode.insertBefore(mk, top(nextBlock));
    else if (prevBlock) top(prevBlock).parentNode.insertBefore(mk, top(prevBlock).nextSibling);
    else return null;
    return mk;
  }

  // ---------------------------------------------------------------------------------------------- pagination
  function paginate(wrapper) {
    const sections = [...wrapper.querySelectorAll(':scope > section')];
    for (const first of sections) {
      let s = first, guard = 0;
      while (guard++ < 2000) {
        const art = s.querySelector(':scope > article');
        if (!art) break;
        const cs = getComputedStyle(s);
        const pageH = parseFloat(cs.minHeight) || parseFloat(cs.height);
        if (!pageH) break;
        const avail = pageH - parseFloat(cs.paddingTop) - parseFloat(cs.paddingBottom);
        const top0 = art.getBoundingClientRect().top;
        const kids = [...art.children];
        let cut = kids.findIndex((k) => k.getBoundingClientRect().bottom - top0 > avail + 1);
        if (cut < 0) break;
        let moveFrom = cut;
        const el = kids[cut];
        if (el.tagName === 'TABLE') {
          const split = splitTable(el, top0, avail);
          if (split) moveFrom = cut + 1;
        }
        // keep headings with the block that follows them, and short captions with the table/figure they introduce
        const isHeading = (k) => /docx_(heading|title)/i.test(k.className);
        const isCaption = (k) => k.tagName === 'P' && /^(表|图|Table|Figure|Fig\.)\s*\d/i.test(norm(k.textContent)) && norm(k.textContent).length <= 60;
        if (moveFrom === cut && moveFrom > 1 && el.tagName === 'TABLE' && isCaption(kids[moveFrom - 1])) moveFrom--;
        while (moveFrom > 1 && isHeading(kids[moveFrom - 1])) moveFrom--;
        if (moveFrom === 0) moveFrom = 1; // a single block taller than the page stays where it is
        const rest = [...art.children].slice(moveFrom);
        if (!rest.length) break;
        const ns = s.cloneNode(false);
        const hdr = s.querySelector(':scope > header'), ftr = s.querySelector(':scope > footer');
        if (hdr) ns.appendChild(hdr.cloneNode(true));
        const na = art.cloneNode(false);
        rest.forEach((k) => na.appendChild(k));
        ns.appendChild(na);
        if (ftr) ns.appendChild(ftr.cloneNode(true));
        s.parentNode.insertBefore(ns, s.nextSibling);
        s = ns;
      }
    }
    return [...wrapper.querySelectorAll(':scope > section')];
  }
  function splitTable(tbl, top0, avail) {
    const rows = [...tbl.querySelectorAll(':scope > tbody > tr, :scope > tr')];
    const idx = rows.findIndex((r) => r.getBoundingClientRect().bottom - top0 > avail + 1);
    const hasHeader = tbl.classList.contains('first-row');
    if (idx <= 0 || (idx === 1 && hasHeader)) return false; // nothing (or only the header) fits: move the whole table
    const clone = tbl.cloneNode(false);
    tbl.querySelectorAll(':scope > colgroup').forEach((c) => clone.appendChild(c.cloneNode(true)));
    const body = document.createElement('tbody');
    // repeat the header row on the continuation page (marked so it is not counted or annotated)
    if (rows[0] && idx > 1 && hasHeader) {
      const h = rows[0].cloneNode(true);
      h.setAttribute('data-hb-repeat', '1');
      h.querySelectorAll('[data-hb-loc]').forEach((e) => e.removeAttribute('data-hb-loc'));
      h.removeAttribute('data-hb-row');
      h.classList.remove('hb-add', 'hb-chg');
      body.appendChild(h);
    }
    rows.slice(idx).forEach((r) => body.appendChild(r));
    clone.appendChild(body);
    clone.setAttribute('data-hb-cont', '1');
    tbl.parentNode.insertBefore(clone, tbl.nextSibling);
    return true;
  }

  /** PAGE / NUMPAGES fields: docx-preview drops w:fldSimple outside runs; we re-insert the numbers per page. */
  async function pageFields(buf) {
    const out = [];
    try {
      const zip = await JSZip.loadAsync(buf);
      for (const name of Object.keys(zip.files)) {
        if (!/^word\/(header|footer)\d*\.xml$/.test(name)) continue;
        const xml = new DOMParser().parseFromString(await zip.file(name).async('string'), 'application/xml');
        for (const p of xml.getElementsByTagNameNS('*', 'p')) {
          let text = '', before = null, kind = null, inField = 0, instr = '';
          const visit = (n) => {
            for (const c of n.childNodes) {
              if (c.nodeType !== 1) continue;
              const ln = c.localName;
              if (ln === 'fldSimple') {
                const k = /\b(NUMPAGES|PAGE)\b/.exec(c.getAttribute('w:instr') || c.getAttributeNS('*', 'instr') || '');
                if (k && before === null) { before = text; kind = k[1]; }
                continue; // its cached result is not rendered by docx-preview
              }
              if (ln === 'fldChar') {
                const t = c.getAttribute('w:fldCharType');
                if (t === 'begin') { inField++; instr = ''; }
                if (t === 'separate') { const k = /\b(NUMPAGES|PAGE)\b/.exec(instr); if (k && before === null) { before = text; kind = k[1]; } }
                if (t === 'end') inField = Math.max(0, inField - 1);
                continue;
              }
              if (ln === 'instrText') { instr += c.textContent; continue; }
              if (ln === 't') { if (!inField) text += c.textContent; continue; }
              if (ln === 'tab') { text += '\t'; continue; }
              visit(c);
            }
          };
          visit(p);
          if (before !== null) out.push({ before, full: text, kind });
        }
      }
    } catch (e) { console.warn('[docx-page] header/footer fields', e); }
    return out;
  }
  function fillPageNumbers(pages, fields) {
    pages.forEach((sec, i) => {
      for (const part of sec.querySelectorAll(':scope > header p, :scope > footer p')) {
        if (part.querySelector('.dp-pgnum')) continue;
        const t = part.textContent;
        const f = fields.find((q) => norm(q.full) === norm(t));
        if (!f) continue;
        const num = document.createElement('span');
        num.className = 'dp-pgnum';
        num.textContent = String(f.kind === 'NUMPAGES' ? pages.length : i + 1);
        // insert at character offset f.before.length
        const w = document.createTreeWalker(part, NodeFilter.SHOW_TEXT);
        let pos = 0, n, done = false;
        const at = f.before.length;
        while ((n = w.nextNode())) {
          const len = n.nodeValue.length;
          if (at <= pos + len) {
            const rest = at - pos < len ? n.splitText(at - pos) : null;
            n.parentNode.insertBefore(num, rest || n.nextSibling);
            done = true;
            break;
          }
          pos += len;
        }
        if (!done) part.appendChild(num);
      }
    });
  }

  // ---------------------------------------------------------------------------------------------- outline
  async function styleLevels(buf) {
    const map = {};
    try {
      const zip = await JSZip.loadAsync(buf);
      const f = zip.file('word/styles.xml');
      if (!f) return map;
      const xml = new DOMParser().parseFromString(await f.async('string'), 'application/xml');
      for (const st of xml.getElementsByTagNameNS('*', 'style')) {
        if (st.getAttribute('w:type') !== 'paragraph') continue;
        const id = st.getAttribute('w:styleId') || '';
        const name = (st.getElementsByTagNameNS('*', 'name')[0] || { getAttribute: () => '' }).getAttribute('w:val') || '';
        const ol = st.getElementsByTagNameNS('*', 'outlineLvl')[0];
        let lvl = ol ? +ol.getAttribute('w:val') + 1 : null;
        const m = /^(?:heading|标题)\s*(\d)$/i.exec(name);
        if (lvl == null && m) lvl = +m[1];
        if (/^title$/i.test(name) || /^标题$/.test(name)) lvl = 0;
        if (lvl != null && lvl < 10) map[id.toLowerCase().replace(/[^a-z0-9]/g, '')] = lvl;
      }
    } catch (e) { console.warn('[docx-page] styles.xml', e); }
    return map;
  }
  function headingLevel(el, levels) {
    for (const c of el.classList) {
      if (!c.startsWith('docx_')) continue;
      const k = c.slice(5).replace(/[^a-z0-9]/gi, '').toLowerCase();
      if (k in levels) return levels[k];
    }
    return null;
  }
  function buildOutline() {
    const list = $('outline-list');
    list.innerHTML = '';
    if (!D.headings.length) { list.innerHTML = '<div class="lt-muted" style="cursor:default">（文档没有使用标题样式）</div>'; return; }
    for (const h of D.headings) {
      const d = document.createElement('div');
      d.className = 'l' + h.level;
      d.textContent = norm(h.el.textContent) || '（空标题）';
      d.title = d.textContent;
      if (h.mark) { const i = document.createElement('i'); i.className = h.mark; i.title = { a: '本节有新增', c: '本节有修改', r: '本节有删除' }[h.mark]; d.appendChild(i); }
      d.onclick = () => { scrollToEl(h.el, 'start'); };
      h.item = d;
      list.appendChild(d);
    }
  }

  // ---------------------------------------------------------------------------------------------- view: zoom, pages, pins
  function zoomValue() {
    if (!D || !D.pages.length) return 1;
    if (S.zoom === 'fit') {
      const pw = D.pageW || 794;
      return clamp((($('scroll').clientWidth - 52) / pw), 0.3, 2.5);
    }
    return S.zoom;
  }
  function applyZoom(keepCenter) {
    if (!D) return;
    const sc = $('scroll');
    const ratio = keepCenter && sc.scrollHeight ? (sc.scrollTop + sc.clientHeight / 2) / sc.scrollHeight : null;
    const z = zoomValue();
    D.wrapper.style.zoom = z;
    $('zoom-pct').textContent = Math.round(z * 100) + '%';
    $('z-fit').classList.toggle('on', S.zoom === 'fit');
    $('z-100').classList.toggle('on', S.zoom === 1);
    if (ratio != null) sc.scrollTop = ratio * sc.scrollHeight - sc.clientHeight / 2;
    drawPins();
    pageIndicator();
  }
  function pageOf(el) {
    const sec = el && el.closest && el.closest('section.docx');
    return sec ? D.pages.indexOf(sec) + 1 : 0;
  }
  function pageIndicator() {
    if (!D) return;
    const sc = $('scroll'), top = sc.getBoundingClientRect().top + sc.clientHeight * 0.33;
    let cur = 1;
    D.pages.forEach((p, i) => { if (p.getBoundingClientRect().top <= top) cur = i + 1; });
    $('page-ind').textContent = `第 ${cur} / ${D.pages.length} 页`;
    // outline: current section
    let ch = null;
    for (const h of D.headings) if (h.el.getBoundingClientRect().top <= top) ch = h;
    D.headings.forEach((h) => h.item && h.item.classList.toggle('cur', h === ch));
  }
  function scrollToEl(el, block) {
    const sc = $('scroll'), r = el.getBoundingClientRect(), sr = sc.getBoundingClientRect();
    const y = block === 'start' ? r.top - sr.top - 24 : r.top - sr.top - (sc.clientHeight - Math.min(r.height, sc.clientHeight * 0.6)) / 2;
    sc.scrollTop += y;
  }
  function flash(el) { el.classList.remove('dp-navcur'); void el.offsetWidth; el.classList.add('dp-navcur'); }

  function findLoc(loc) {
    if (!D) return null;
    if (/^tbl\[\d+\]\/r\[\d+\]$/.test(loc)) return D.wrapper.querySelector(`[data-hb-row="${loc}"]`);
    return D.wrapper.querySelector(`[data-hb-loc="${CSS.escape(loc)}"]`);
  }
  function anchorPoint(a) {
    // -> {x,y} in .dp-content coordinates (unzoomed container px), or null
    const an = a.anchor || {};
    const cont = $('content').getBoundingClientRect();
    let el = null, ox = an.ox ?? 0, oy = an.oy ?? 0;
    const loc = a.locator || '';
    const pm = /^page\[(\d+)\]@xy:([\d.]+),([\d.]+)$/.exec(loc);
    if (pm) { el = D.pages[+pm[1] - 1]; ox = +pm[2]; oy = +pm[3]; }
    else el = findLoc(loc.replace(/@.*$/, ''));
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return { x: r.left - cont.left + clamp(ox, 0, 1) * r.width, y: r.top - cont.top + clamp(oy, 0, 1) * Math.min(r.height, 400), el };
  }
  function drawPins() {
    const P = $('pins');
    P.innerHTML = '';
    if (!D) return;
    HBLens.annotations.forEach((a, i) => {
      const pt = anchorPoint(a);
      if (!pt) return;
      const p = document.createElement('div');
      p.className = 'hb-pin';
      p.dataset.state = a.state || 'open';
      p.dataset.id = a.id || '';
      p.style.left = pt.x + 'px'; p.style.top = pt.y + 'px';
      p.title = `${a.locator}${a.note ? '\n' + a.note : ''}`;
      p.innerHTML = `<span>${i + 1}</span>`;
      P.appendChild(p);
    });
  }

  // ---------------------------------------------------------------------------------------------- interaction
  function locate(target, cx, cy) {
    const sec = target.closest('section.docx');
    if (!sec || !D || !D.pages.includes(sec)) return null;
    let el = target.closest('[data-hb-loc]');
    if (el && el.closest('.dp-delbody')) el = null;
    if (el && !D.wrapper.contains(el)) el = null;
    if (el) {
      const r = el.getBoundingClientRect();
      const loc = el.getAttribute('data-hb-loc');
      const cell = /^tbl\[(\d+)\]\/r\[(\d+)\]\/c\[(\d+)\]$/.exec(loc);
      const p = /^p\[(\d+)\]$/.exec(loc);
      const anchor = { block: cell ? 'cell' : 'p', page: pageOf(el), ox: r.width ? (cx - r.left) / r.width : 0, oy: r.height ? (cy - r.top) / Math.min(r.height, 400) : 0 };
      if (p) anchor.index = +p[1];
      if (cell) Object.assign(anchor, { table: +cell[1], row: +cell[2], col: +cell[3] });
      if (el.classList.contains('hb-add')) anchor.diff = 'added';
      else if (el.classList.contains('hb-chg') || (el.closest('tr') && el.closest('tr').classList.contains('hb-chg'))) anchor.diff = 'changed';
      return { locator: loc, anchor, excerpt: excerptOf(el), el };
    }
    const r = sec.getBoundingClientRect();
    const x = (cx - r.left) / r.width, y = (cy - r.top) / r.height;
    const page = D.pages.indexOf(sec) + 1;
    return { locator: `page[${page}]@xy:${fmt2(x)},${fmt2(y)}`, anchor: { block: 'page', page, ox: x, oy: y, x, y }, excerpt: `第 ${page} 页空白处`, el: sec };
  }
  function excerptOf(el) {
    const c = el.cloneNode(true);
    c.querySelectorAll('del.hb-wdel').forEach((d) => d.remove());
    const t = norm(c.textContent);
    return t.length > 80 ? t.slice(0, 80) + '…' : t || (el.querySelector('img') ? '[图片]' : '（空段落）');
  }
  let selEl = null;
  $('content').addEventListener('mouseup', (e) => {
    if (e.button !== 0 || !D) return;
    if (e.target.closest('.hb-delmark')) return;
    const sel = window.getSelection();
    const txt = sel && !sel.isCollapsed ? norm(sel.toString()) : '';
    let hit;
    if (txt) {
      const node = sel.anchorNode && (sel.anchorNode.nodeType === 1 ? sel.anchorNode : sel.anchorNode.parentElement);
      hit = node && locate(node, e.clientX, e.clientY);
      if (hit) { hit.anchor.quote = txt.slice(0, 500); hit.excerpt = txt.length > 120 ? txt.slice(0, 120) + '…' : txt; }
    } else hit = locate(e.target, e.clientX, e.clientY);
    if (!hit) return;
    if (selEl) selEl.classList.remove('dp-sel');
    selEl = hit.el !== D.pages[hit.anchor.page - 1] ? hit.el : null;
    if (selEl) selEl.classList.add('dp-sel');
    HBLens.point({ locator: hit.locator, anchor: hit.anchor, excerpt: hit.excerpt });
  });

  function navStep(dir) {
    if (!D || !D.marks.length) return;
    const n = D.marks.length;
    if (S.nav < 0) {
      // first jump: the first change below the top of the viewport
      const top = $('scroll').getBoundingClientRect().top;
      const i = D.marks.findIndex((m) => m.el.getBoundingClientRect().top > top + 10);
      S.nav = dir > 0 ? (i < 0 ? 0 : i) : (i <= 0 ? n - 1 : i - 1);
    } else S.nav = (S.nav + dir + n) % n;
    const m = D.marks[S.nav];
    const el = m.el.tagName === 'TR' && m.el.classList.contains('hb-delrow') ? m.el.querySelector('.hb-delmark') : m.el;
    scrollToEl(el);
    flash(el);
    $('chg').title = `第 ${S.nav + 1} / ${n} 处`;
  }

  function persist() {
    if (!D) return;
    const sc = $('scroll');
    HBLens.setState({ zoom: S.zoom, outline: S.outline, scrollTop: sc.scrollTop, scrollRatio: sc.scrollHeight ? sc.scrollTop / sc.scrollHeight : 0 });
  }

  $('outline-btn').onclick = () => { S.outline = !S.outline; root.toggleAttribute('data-outline', S.outline); $('outline-btn').classList.toggle('on', S.outline); applyZoom(true); persist(); };
  $('z-fit').onclick = () => { S.zoom = 'fit'; applyZoom(true); persist(); };
  $('z-100').onclick = () => { S.zoom = 1; applyZoom(true); persist(); };
  $('z-in').onclick = () => { S.zoom = clamp(Math.round((zoomValue() + 0.1) * 10) / 10, 0.3, 3); applyZoom(true); persist(); };
  $('z-out').onclick = () => { S.zoom = clamp(Math.round((zoomValue() - 0.1) * 10) / 10, 0.3, 3); applyZoom(true); persist(); };
  $('prev-chg').onclick = () => navStep(-1);
  $('next-chg').onclick = () => navStep(1);
  $('scroll').addEventListener('scroll', () => { pageIndicator(); clearTimeout(S.st); S.st = setTimeout(persist, 300); });
  $('scroll').addEventListener('wheel', (e) => {
    if (!e.ctrlKey) return;
    e.preventDefault();
    S.zoom = clamp(zoomValue() * (e.deltaY < 0 ? 1.1 : 1 / 1.1), 0.3, 3);
    applyZoom(true);
  }, { passive: false });
  window.addEventListener('resize', () => { if (S.zoom === 'fit') applyZoom(true); else drawPins(); });
  window.addEventListener('keydown', (e) => {
    if (e.key === 'F7') { navStep(e.shiftKey ? -1 : 1); e.preventDefault(); }
  });

  HBLens.onAnnotations(() => drawPins());
  HBLens.onFocus((m) => {
    if (!D) return;
    const pt = anchorPoint({ locator: m.locator || '', anchor: m.anchor });
    if (!pt) return;
    scrollToEl(pt.el);
    flash(pt.el);
    drawPins();
    const ann = HBLens.annotations.find((a) => a.locator === m.locator);
    const pin = ann && $('pins').querySelector(`.hb-pin[data-id="${CSS.escape(ann.id || '')}"]`);
    if (pin) { pin.classList.remove('hb-flash'); void pin.offsetWidth; pin.classList.add('hb-flash'); }
  });

  // ---------------------------------------------------------------------------------------------- load
  HBLens.onLoad(async (msg) => {
    const my = ++loadToken;
    const t = msg.target || {};
    const name = t.name || (t.path || t.url || '').split(/[\\/]/).pop();
    const st = msg.state || {};
    if (!D) { // first mount: restore persisted view options
      if (st.zoom != null) S.zoom = st.zoom;
      if (st.outline != null) S.outline = st.outline;
    }
    root.toggleAttribute('data-outline', S.outline);
    $('outline-btn').classList.toggle('on', S.outline);
    const stepN = msg.step ? msg.step.n : null;
    $('title').textContent = name;
    $('title').title = t.path || t.url || '';
    $('step').textContent = stepN != null ? `第 ${stepN} 步` : '';
    try {
      const [buf, pbuf] = await Promise.all([
        HBLens.fetchBytes(bust(t.url, stepN)),
        msg.prev ? HBLens.fetchBytes(bust(msg.prev.url, msg.prev.step)).catch((e) => { console.warn('[docx-page] prev', e); return null; }) : null,
      ]);
      if (my !== loadToken) return null;
      // render the new version off-screen, decorate + paginate there, then swap it in (no flash, scroll kept)
      const cur = await renderDocx(buf, $('stage-next'), 'docx');
      let prevR = null;
      if (pbuf) {
        try { prevR = await renderDocx(pbuf, $('stage-prev'), 'docxp'); } catch (e) { console.warn('[docx-page] prev render', e); }
      }
      if (my !== loadToken) { cur.styles.remove(); if (prevR) prevR.styles.remove(); return null; }
      await nextFrame();
      const cb = collectBlocks(cur.wrapper, true);
      let ch = null, marks = [];
      if (prevR) {
        const pb = collectBlocks(prevR.wrapper, false);
        const r = diffAndDecorate(cb.blocks, pb.blocks);
        ch = r.ch; marks = r.marks;
      }
      const [fields, levels] = await Promise.all([pageFields(buf), styleLevels(buf)]);
      const pages = paginate(cur.wrapper);
      fillPageNumbers(pages, fields);
      if (my !== loadToken) { cur.styles.remove(); if (prevR) prevR.styles.remove(); return null; }
      // headings (+ whether their section contains changes)
      const headings = [];
      cur.wrapper.querySelectorAll('section > article p').forEach((p) => {
        if (p.closest('td, .dp-delbody')) return;
        const lv = headingLevel(p, levels);
        if (lv != null) headings.push({ el: p, level: lv });
      });
      for (const m of marks) {
        let h = null;
        for (const x of headings) { if (x.el.compareDocumentPosition(m.el) & Node.DOCUMENT_POSITION_FOLLOWING || x.el === m.el) h = x; else break; }
        if (h) h.mark = h.mark === 'c' || m.kind === 'c' ? 'c' : h.mark || m.kind;
      }
      // swap in
      const sc = $('scroll');
      const keepTop = D ? sc.scrollTop : null;
      const oldStyles = curStyle, oldWrapper = D && D.wrapper;
      const oldBlobs = oldWrapper ? [...oldWrapper.querySelectorAll('img[src^="blob:"]')].map((i) => i.src) : [];
      $('content').innerHTML = '';
      $('content').appendChild(cur.wrapper);
      curStyle = cur.styles;
      if (oldStyles) oldStyles.remove();
      if (prevR) { prevR.styles.remove(); $('stage-prev').innerHTML = ''; }
      $('stage-next').innerHTML = '';
      oldBlobs.forEach((u) => URL.revokeObjectURL(u));
      const pageW = pages[0] ? pages[0].offsetWidth : 794;
      D = { wrapper: cur.wrapper, pages, blocks: cb.blocks, marks, headings, pageW, ch };
      S.nav = -1;
      root.toggleAttribute('data-nochg', !ch);
      $('chg').innerHTML = ch ? `<span class="a" title="新增段落/行">＋${ch.added}</span><span class="c" title="修改段落/行">～${ch.changed}</span><span class="r" title="删除段落/行">－${ch.removed}</span>` : '';
      $('prev-chg').disabled = $('next-chg').disabled = !marks.length;
      showMsg('');
      buildOutline();
      applyZoom(false);
      if (keepTop != null) sc.scrollTop = keepTop;
      else if (st.scrollRatio) sc.scrollTop = st.scrollRatio * sc.scrollHeight;
      else if (st.scrollTop) sc.scrollTop = st.scrollTop;
      pageIndicator();
      drawPins();
      await nextFrame();
      drawPins();
      return {
        pages: pages.length, paragraphs: cb.paragraphs, tables: cb.tables, headings: headings.length,
        changes: ch || { added: 0, changed: 0, removed: 0 },
      };
    } catch (e) {
      if (my === loadToken) showMsg(`无法显示「${name}」\n${(e && e.message) || e}`);
      throw e;
    }
  });
})();
