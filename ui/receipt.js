// A worker's receipt, shown as what it says instead of as the JSON it arrives in: how the work ended, what got
// done, how many decisions went onto the board, what it produced (each one opens on the stage), what blocks it.
// Used wherever a reply is drawn (conversation, black board, a seat's track). The JSON itself stays one click away.
import { h, basename } from './util.js';
import { inline } from './md.js';

const ENDED = { done: '做完了', in_progress: '还没做完', blocked: '卡住了', failed: '失败了' };

/** The receipt a reply entry carries, when it is a filled-in one (an invalid or missing receipt has no such list). */
export function receiptOf(e) {
  const r = e?.data?.receipt;
  return r && Array.isArray(r.completed) ? r : null;
}

/** open: start unfolded (the conversation); folded, the first line alone says how it ended and how much there is. */
export function receiptCard(e, ui, { open = false } = {}) {
  const r = receiptOf(e);
  if (!r) return null;
  const made = r.artifact_paths || [];
  const count = (n, word) => (n ? `${n} ${word}` : null);
  const head = [ENDED[r.status] || r.status, count(r.completed.length, '件事'), count((r.decisions || []).length, '条决定'), count(made.length, '个成果')].filter(Boolean).join(' · ');
  const raw = h('button.bb-link', { type: 'button' }, '原始回执');
  raw.onclick = (ev) => { ev.stopPropagation(); ui.inspectJSON?.(`回执 › #${e.seq}`, r); };
  const chip = (path) => {
    const b = h('button.rc-made', { type: 'button' }, basename(path));
    b.title = path;
    b.onclick = (ev) => { ev.stopPropagation(); ui.openRef?.({ path }); };
    return b;
  };
  const card = h('details.rc', { dataset: { status: r.status || '' } },
    h('summary.rc-head', head),
    r.blocker ? h('div.rc-block', r.blocker) : null,
    r.completed.length ? h('ul.rc-done', r.completed.map((x) => h('li', inline(String(x))))) : null,
    (r.decisions || []).length ? h('div.rc-note', `它自己拿的 ${r.decisions.length} 条主意已逐条贴在黑板上。`) : null,
    made.length ? h('div.rc-mades', made.map(chip)) : null,
    (r.missing || []).length ? h('div.rc-note', `它报了但找不到的文件：${r.missing.join('、')}`) : null,
    h('div.rc-foot', raw));
  card.open = open;
  card.addEventListener('click', (ev) => ev.stopPropagation()); // folding it is not a click on the row around it
  return card;
}
