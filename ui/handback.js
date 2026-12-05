// What a seat handed back with its work order (its hand_back), shown as what it says instead of as the JSON it is
// filed as: how the work ended, what it decided by itself, what it left unverified, the question it leaves. What it made
// opens from the reply's own references. The full reply and the JSON stay one click away.
import { h } from './util.js';
import { inline, renderMarkdown } from './md.js';

/** The hand-back a reply entry carries, when its turn filed one. */
export function handBackOf(e) {
  const b = e?.data?.hand_back;
  return b && typeof b === 'object' && b.status ? b : null;
}

/** A hand-back as a card. text: the reply it came with (shown folded when it says more than the summary); label: what
 *  the JSON view is titled; open: start unfolded (the conversation); folded, the first line alone says how it ended. */
export function handBackView(b, store, ui, { text = '', label = '交回', open = false } = {}) {
  const said = store.state?.words?.order?.reasons || {};
  const decided = b.decisions || [], made = b.artifacts || [], unsure = b.unverified || [];
  const count = (n, word) => (n ? `${n} ${word}` : null);
  const head = [said[b.status] || b.status, count(decided.length, '条自己定的'), count(made.length, '个成果')].filter(Boolean).join(' · ');
  const full = String(text || '').trim();
  const raw = h('button.bb-link', { type: 'button' }, '原始');
  raw.onclick = (ev) => { ev.stopPropagation(); ui.inspectJSON?.(label, b); };
  const card = h(`details.hb-card.hb-${b.status}`,
    h('summary.hb-head', head),
    b.question ? h('div.hb-ask', h('span.q-mark', '?'), h('span', inline(b.question))) : null,
    b.summary ? h('div.hb-sum', renderMarkdown(b.summary)) : null,
    decided.length ? h('ul.hb-list', decided.map((x) => h('li', inline(String(x))))) : null,
    unsure.length ? h('ul.hb-list.hb-unsure', unsure.map((x) => h('li', inline(String(x))))) : null,
    full && full !== String(b.summary || '').trim() ? h('details.hb-full', h('summary', '全文'), renderMarkdown(full)) : null,
    h('div.hb-foot', raw));
  card.open = open;
  card.addEventListener('click', (ev) => ev.stopPropagation()); // folding it is not a click on the row around it
  return card;
}

/** The card for a reply entry that carries a hand-back, else null. */
export function handBackCard(e, store, ui, { open = false } = {}) {
  const b = handBackOf(e);
  return b ? handBackView(b, store, ui, { text: e.text, label: `交回 › #${e.seq}`, open }) : null;
}
