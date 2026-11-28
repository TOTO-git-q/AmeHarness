// All acceptance pictures in one go (each run: scratch HUB, real kernel, demo/seed.py, offscreen Electron):
//   node app/shots.mjs [outDir=.tmp/B/shots] [filter]
// 01–12 come from one seeded orchestra (a fresh offscreen window per picture; 01b = the left column switched to 黑板,
// 09b = the storage-drive window), 20–25 from the six artefact scenes, 30 is the main view at 1366×768. Exit code 0 = every picture captured with no renderer console error.
import { spawn } from 'node:child_process';
import path from 'node:path';
import fs from 'node:fs';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const ELECTRON = process.env.HB_ELECTRON || 'C:\\dev\\electron33\\electron.exe';
const out = path.resolve(process.argv[2] || path.join(ROOT, '.tmp', 'B', 'shots'));
const filter = process.argv[3] || '';
fs.mkdirSync(out, { recursive: true });

const ORCH = ['01-main:-', '01b-blackboard:blackboard', '09b-hub-drive:settle:win=hub', '02-topology-link:hover-node', '03-worklog-anchor:hover-badge', '04-seat-window:seat-window', '05-seat-shifts:seat-shifts',
  '06-seat-actions:seat-actions', '07-relay-timeline:relay', '08-inspector:inspector', '09-sessions:sessions', '10-delete-confirm:delete-confirm',
  '11-anchor-to-chat:anchor-to-chat', '12-compare:compare', 'motion:-'].filter((x) => !filter || x.includes(filter));
const SCENES = [['web', '20-web'], ['docx', '21-docx'], ['xlsx', '22-xlsx'], ['pptx', '23-pptx'], ['three', '24-three'], ['media', '25-media']].filter(([, f]) => !filter || f.includes(filter));

function run(args) {
  return new Promise((resolve) => {
    const p = spawn(ELECTRON, ['.', '--', ...args], { cwd: ROOT, windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] });
    let o = '';
    p.stdout.on('data', (c) => { o += c; });
    p.stderr.on('data', (c) => { o += c; });
    p.on('exit', (code) => {
      let rep = null;
      try { const i = o.indexOf('{'); rep = JSON.parse(o.slice(i, o.lastIndexOf('\n}') + 2)); } catch { /* keep raw */ }
      resolve({ code, rep, raw: o.slice(-1500) });
    });
  });
}

const jobs = [];
if (ORCH.length) jobs.push(run(['--shot', 'orchestra', out, '--batch', ORCH.join(',')]).then((r) => ({ name: 'orchestra', ...r })));
for (const [scene, file] of SCENES) jobs.push(run(['--shot', scene, path.join(out, file + '.png')]).then((r) => ({ name: file, ...r })));
if (!filter || '30-small'.includes(filter)) jobs.push(run(['--shot', 'orchestra', path.join(out, '30-small.png'), '--size', '1366x768']).then((r) => ({ name: '30-small', ...r })));
// the same small screen with the left column on 黑板 (the drive fails the shot if anything overflows the column)
if (!filter || '30b-small-blackboard'.includes(filter)) jobs.push(run(['--shot', 'orchestra', path.join(out, '30b-small-blackboard.png'), '--size', '1366x768', '--drive', 'blackboard-act']).then((r) => ({ name: '30b-small-blackboard', ...r })));
const res = await Promise.all(jobs);
let ok = true;
for (const r of res) {
  const good = r.code === 0;
  ok = ok && good;
  console.log(`${good ? 'ok  ' : 'FAIL'} ${r.name}${r.rep?.seed?.skipped?.length ? '  skipped:' + r.rep.seed.skipped.join(',') : ''}`);
  if (!good) console.log('     ' + (r.rep ? JSON.stringify(r.rep.errors).slice(0, 800) : r.raw));
}
process.exit(ok ? 0 : 1);
