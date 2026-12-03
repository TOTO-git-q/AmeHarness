// A small Markdown reader for seat replies. No dependencies and no HTML strings: every node is built with the DOM
// API and every piece of text lands in a text node, so nothing a seat writes can become markup or script.
// Blocks: fenced code (language bar + copy key), # / ## / ### headings, - / 1. lists, > quotes, --- rules, simple
// pipe tables, paragraphs (single line breaks kept, as in a chat). Inline: `code`, **bold**, *italic*, [text](url)
// and bare http(s) links (opened outside, no referrer).
import { h, openFence, isCloseFence, stripFenceIndent } from './util.js';
const HEADING = /^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/;
const RULE = /^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/;
const QUOTE = /^\s{0,3}>\s?(.*)$/;
const BULLET = /^(\s{0,6})([-*+])\s+(.*)$/;
const ORDERED = /^(\s{0,6})(\d{1,9})[.)]\s+(.*)$/;
const TABLE_SEP = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/;
const SAFE_URL = /^https?:\/\/[^\s<>"']+$/i;

/** Copy text to the clipboard (async API first, a hidden textarea as the fallback). */
export async function copyText(text) {
  try { await navigator.clipboard.writeText(text); return true; } catch { /* fall back below */ }
  const ta = h('textarea', { style: { position: 'fixed', left: '-9999px', top: '0' } });
  ta.value = text;
  document.body.append(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch { ok = false; }
  ta.remove();
  return ok;
}

/* ---------------------------------------------------------------- inline */
function codeSpan(s) {
  return s.length >= 2 && s.startsWith(' ') && s.endsWith(' ') && /[^ ]/.test(s) ? s.slice(1, -1) : s;
}
const INLINE = [
  { re: /(?<!`)(`+)([^\n]+?)(?<!`)\1(?!`)/, make: (m) => h('code.md-ic', codeSpan(m[2])) },
  { re: /\*\*([^*\n](?:[^\n]*?[^*\n])?)\*\*/, make: (m) => h('strong', inline(m[1])) },
  { re: /__([^_\n](?:[^\n]*?[^_\n])?)__/, make: (m) => h('strong', inline(m[1])) },
  { re: /(^|[^*\w])\*([^*\s](?:[^*\n]*?[^*\s])?)\*(?!\*)/, lead: true, make: (m) => h('em', inline(m[2])) },
  { find: findLink, make: (m) => (SAFE_URL.test(m[2]) ? link(m[2], inline(m[1]))
    : localPath(m[2]) ? fileLink(localPath(m[2]), inline(m[1])) : m[0]) },
  { re: /https?:\/\/[^\s<>"'`)\]]+[^\s<>"'`)\].,;:!?。，；：！？]/, make: (m) => link(m[0], m[0]) },
];
/** The first inline link in `s`, read the way Markdown defines one: [label](target) with an optional "title".
 *  The target is bare (no spaces; parentheses inside it must balance) or in angle brackets, which is how a path
 *  with spaces is written: [notes](</E:/my folder/notes.md>). Returns [whole, label, target] with .index, like a
 *  RegExp match, or null. */
export function findLink(s) {
  for (let open = s.indexOf('['); open !== -1; open = s.indexOf('[', open + 1)) {
    const close = s.indexOf('](', open + 1);
    if (close === -1) return null;
    const label = s.slice(open + 1, close);
    if (!label || /[\]\n]/.test(label)) continue;
    let i = close + 2;
    let target = null;
    if (s[i] === '<') {
      const end = s.indexOf('>', i + 1);
      if (end === -1 || /[<\n]/.test(s.slice(i + 1, end))) continue;
      target = s.slice(i + 1, end);
      i = end + 1;
    } else {
      const from = i;
      let depth = 0;
      for (; i < s.length && !/\s/.test(s[i]); i++) {
        if (s[i] === '(') depth++;
        else if (s[i] === ')') { if (!depth) break; depth--; }
      }
      if (depth) continue;
      target = s.slice(from, i);
    }
    const tail = /^(?:[ \t]+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?[ \t]*\)/.exec(s.slice(i));
    if (!target.trim() || !tail) continue;
    const m = [s.slice(open, i + tail[0].length), label, target.trim()];
    m.index = open;
    return m;
  }
  return null;
}
function link(href, kids) { return h('a.md-a', { href, target: '_blank', rel: 'noopener noreferrer' }, kids); }
/** A link target that names a file on this machine (file:///E:/a.py, /E:/a.py, E:\a.py, or a relative path) -> the
 *  path, without a #fragment or ?query; anything with another scheme (mailto:, javascript:, …) -> null. */
export function localPath(target) {
  let s = String(target || '').trim();
  if (!s || s.startsWith('#')) return null;
  s = s.replace(/^file:\/\/\/?/i, '');
  if (/^\/[A-Za-z]:[\\/]/.test(s)) s = s.slice(1);
  if (/^[A-Za-z][A-Za-z0-9+.-]+:/.test(s) && !/^[A-Za-z]:[\\/]/.test(s)) return null;
  s = s.replace(/[?#].*$/, '');
  try { s = decodeURIComponent(s); } catch { /* keep as written */ }
  return s || null;
}
// opened on the stage by the host (chat.js listens for clicks on .md-file), never by the browser
function fileLink(path, kids) { return h('a.md-a.md-file', { href: '#', dataset: { path } }, kids); }

/** Inline Markdown -> an array of nodes / strings (strings become text nodes in h()). */
export function inline(text) {
  const out = [];
  let rest = String(text ?? '');
  while (rest) {
    let best = null;
    for (const p of INLINE) {
      const m = p.find ? p.find(rest) : p.re.exec(rest);
      if (!m) continue;
      const at = m.index + (p.lead ? m[1].length : 0);
      if (!best || at < best.at) best = { p, m, at };
    }
    if (!best) { out.push(rest); break; }
    const { p, m, at } = best;
    if (at > 0) out.push(rest.slice(0, at));
    out.push(p.make(m));
    rest = rest.slice(m.index + m[0].length);
  }
  return out;
}

/** Text with its single line breaks kept (a chat paragraph). */
function lines(text) {
  const parts = String(text).split('\n');
  return parts.flatMap((l, i) => (i ? [h('br'), ...inline(l)] : inline(l)));
}

/* ---------------------------------------------------------------- blocks */
function codeBlock(lang, code) {
  const btn = h('button.md-copy', { type: 'button' }, '复制');
  let t = null;
  btn.onclick = async (ev) => {
    ev.stopPropagation();
    const ok = await copyText(code);
    btn.textContent = ok ? '✓ 已复制' : '复制失败';
    btn.classList.toggle('done', ok);
    clearTimeout(t);
    t = setTimeout(() => { btn.textContent = '复制'; btn.classList.remove('done'); }, 1500);
  };
  return h('div.md-code', h('div.md-code-bar', h('span.md-lang', lang || 'code'), btn), h('pre.md-pre', h('code', code)));
}

function listBlock(rows, ordered) {
  const el = h(ordered ? 'ol.md-list' : 'ul.md-list');
  if (ordered && rows[0].n != null && rows[0].n !== 1) el.setAttribute('start', String(rows[0].n));
  for (const r of rows) el.append(h('li', r.body.length > 1 || openFence(r.body[0]) ? blocks(r.body.join('\n')) : inline(r.body[0] || '')));
  return el;
}

function tableBlock(head, body) {
  const cells = (l) => l.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map((c) => c.trim());
  return h('div.md-table-wrap', h('table.md-table',
    h('thead', h('tr', cells(head).map((c) => h('th', inline(c))))),
    h('tbody', body.map((l) => h('tr', cells(l).map((c) => h('td', inline(c))))))));
}

/** Markdown text -> an array of block nodes. */
function blocks(src) {
  const L = String(src ?? '').replace(/\r\n?/g, '\n').split('\n');
  const out = [];
  let para = [];
  const flush = () => { if (para.length) { out.push(h('p.md-p', lines(para.join('\n')))); para = []; } };
  for (let i = 0; i < L.length; i++) {
    const line = L[i];
    const f = openFence(line);
    if (f) {
      flush();
      const body = [];
      let j = i + 1;
      for (; j < L.length; j++) {
        if (isCloseFence(L[j], f)) break;
        body.push(stripFenceIndent(L[j], f.indent));
      }
      out.push(codeBlock(f.lang, body.join('\n'))); // an unclosed fence (still streaming) runs to the end
      i = j;
      continue;
    }
    if (!line.trim()) { flush(); continue; }
    const hd = HEADING.exec(line);
    if (hd) { flush(); const n = Math.min(3, hd[1].length); out.push(h(`div.md-h.md-h${n}`, inline(hd[2]))); continue; }
    if (RULE.test(line) && !para.length) { flush(); out.push(h('hr.md-hr')); continue; }
    if (QUOTE.test(line)) {
      flush();
      const body = [];
      let qFence = null;
      while (i < L.length) {
        const qm = QUOTE.exec(L[i]);
        if (!qm && !qFence) break;
        const inner = qm ? qm[1] : L[i];
        if (!qFence) qFence = openFence(inner);
        else if (isCloseFence(inner, qFence)) qFence = null;
        body.push(inner);
        i++;
      }
      i--;
      out.push(h('blockquote.md-quote', blocks(body.join('\n'))));
      continue;
    }
    if (line.includes('|') && i + 1 < L.length && TABLE_SEP.test(L[i + 1]) && L[i + 1].includes('-')) {
      flush();
      const head = line;
      const body = [];
      i += 2;
      while (i < L.length && L[i].includes('|') && L[i].trim()) body.push(L[i++]);
      i--;
      out.push(tableBlock(head, body));
      continue;
    }
    const b = BULLET.exec(line), o = b ? null : ORDERED.exec(line);
    if (b || o) {
      flush();
      const ordered = !!o;
      const rx = ordered ? ORDERED : BULLET;
      const base = (b || o)[1].length;
      const rows = [];
      let listFence = null;
      for (; i < L.length; i++) {
        if (listFence) {
          const cur = rows[rows.length - 1];
          const stripped = stripFenceIndent(L[i], cur.indent);
          if (isCloseFence(stripped, listFence)) listFence = null;
          cur.body.push(stripped);
          continue;
        }
        const m = rx.exec(L[i]);
        if (m && m[1].length <= base + 1) {
          const indent = L[i].length - m[3].length;
          rows.push({ n: ordered ? Number(m[2]) : null, indent, body: [m[3]] });
          listFence = openFence(m[3]);
          continue;
        }
        if (!rows.length) break;
        if (!L[i].trim()) {
          // a blank line ends the list unless the next line carries on inside it (indented or another item)
          const nx = L[i + 1];
          if (nx != null && (/^\s{2,}\S/.test(nx) || rx.test(nx))) { rows[rows.length - 1].body.push(''); continue; }
          break;
        }
        const cur = rows[rows.length - 1];
        if (/^\s{2,}/.test(L[i]) || !(BULLET.test(L[i]) || ORDERED.test(L[i]) || openFence(L[i]) || HEADING.test(L[i]) || QUOTE.test(L[i]))) {
          const stripped = stripFenceIndent(L[i], cur.indent);
          listFence = openFence(stripped);
          cur.body.push(stripped);
          continue;
        }
        break;
      }
      i--;
      out.push(listBlock(rows, ordered));
      continue;
    }
    para.push(line);
  }
  flush();
  return out;
}

/** Render a reply as Markdown into a container element. */
export function renderMarkdown(text, cls = '') {
  return h(`div.md${cls ? '.' + cls : ''}`, blocks(text));
}

/** How deep a rendered block starts a section: a heading by its level, a paragraph that opens in bold as the
 *  deepest one, anything else 0 (it belongs to the section it follows). */
function sectionLevel(el) {
  const head = [...el.classList].map((c) => /^md-h(\d)$/.exec(c)).find(Boolean);
  if (head) return Number(head[1]);
  const first = el.firstChild;
  return el.classList.contains('md-p') && first?.nodeType === 1 && /^(B|STRONG)$/.test(first.tagName) ? 9 : 0;
}

/** A long reply for someone who will not read all of it: its opening stays, the rest closes into the outline its
 *  own headings give (deeper headings nest inside shallower ones). `policy` is the kit's words.reading. */
export function folded(md, policy) {
  const all = [...md.children];
  if (!policy?.fold_after || md.textContent.length <= policy.fold_after || all.length < 3) return md;
  const firstHead = all.findIndex((el, i) => i > 0 && sectionLevel(el));
  const lead = all.slice(0, firstHead < 0 ? 1 : firstHead);
  const stack = [{ level: 0, body: h('div.md', lead) }];
  let loose = null; // a closed stretch that has no heading of its own
  for (const el of all.slice(lead.length)) {
    const level = sectionLevel(el);
    if (!level && stack.length === 1) {
      if (!loose) { loose = h('details.fold', h('summary')); stack[0].body.append(loose); }
      loose.append(el);
      loose.firstChild.textContent = String(policy.rest || '').replace('{n}', loose.children.length - 1);
      continue;
    }
    if (!level) { stack[stack.length - 1].body.append(el); continue; }
    loose = null;
    while (stack.length > 1 && stack[stack.length - 1].level >= level) stack.pop();
    const title = level === 9 ? el.firstChild.textContent.replace(/[：:\s]+$/, '') : el.textContent;
    const section = h('details.fold', h('summary', title));
    if (level === 9) section.append(el);
    stack[stack.length - 1].body.append(section);
    stack.push({ level, body: section });
  }
  return stack[0].body;
}
