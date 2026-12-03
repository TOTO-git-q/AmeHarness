// Tells the desktop shell when something now needs the person: a seat answered them, asked them a question, a turn
// of theirs failed, or the kernel raised a notice of the alerting tier. The shell decides whether to show it (only
// while the workbench is not in front) and what to call it (app/shell.json `notify`); a browser has no shell and
// nothing happens.
import { HUMAN } from './util.js';

/** Which kind of call for attention a new board entry is, or null. */
function attention(e) {
  const d = e.data || {};
  if (e.from === HUMAN) return null;
  if (d.kind === 'heartbeat_notice') return d.tier === 'os_tray_alert' && !d.quiet_suppressed ? 'notice' : null;
  if (!(e.to || []).includes(HUMAN)) return null;
  if (e.kind === 'ask') return 'ask';
  if (e.kind !== 'msg' || !d.turn || d.live) return null;
  if (d.status === 'stopped') return null; // the person stopped it themselves
  return d.error || (d.status && d.status !== 'done') ? 'failed' : 'reply';
}

export function initNotify(store) {
  const notify = window.hbShell?.notify;
  if (typeof notify !== 'function') return;
  store.on('entry', (e) => {
    const kind = e && attention(e);
    if (!kind) return;
    const said = kind === 'failed' && e.data?.error ? String(e.data.error) : store.shown(e.text, e.from);
    notify({ kind, who: store.label(e.from), text: said.split('\n').map((line) => line.trim()).find(Boolean) || '' });
  });
}
