// Ad-hoc screenshots of a lens through the dev host, for eyeballing details verify.js does not reach.
//   electron lenses/_dev/shot.js <lens> <out.png> <url1>[,<url2>...] [--v <index>] [--theme light] [--annotate]
//                               [--eval "<js run inside the lens iframe before capture>"] [--size 1400x900] [--lens-only]
'use strict';
const { app, BrowserWindow } = require('electron');
const path = require('path');
const fs = require('fs');
const { pathToFileURL } = require('url');

const REPO = path.resolve(__dirname, '..', '..');
const a = process.argv.slice(2);
const opt = (k, d) => { const i = a.indexOf(k); return i >= 0 ? a[i + 1] : d; };
const VALUED = ['--v', '--theme', '--eval', '--size'];
const [lens, out, urls] = a.filter((x, i) => !x.startsWith('--') && !(i > 0 && VALUED.includes(a[i - 1])));
const [W, H] = opt('--size', '1400x900').split('x').map(Number);
app.setPath('userData', path.join(REPO, '.tmp', 'C', 'shot-profile-' + process.pid));
app.commandLine.appendSwitch('ignore-gpu-blocklist');
app.commandLine.appendSwitch('force-device-scale-factor', '1');
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

app.whenReady().then(async () => {
  const { startServer } = await import(pathToFileURL(path.join(__dirname, 'serve.mjs')).href);
  const srv = await startServer({ port: 0 });
  const win = new BrowserWindow({ width: W, height: H, show: false, useContentSize: true, webPreferences: { offscreen: true, backgroundThrottling: false } });
  win.webContents.setFrameRate(30);
  win.webContents.on('console-message', (e, level, msg) => { if (level >= 2) console.log('[console]', msg); });
  const js = (c) => win.webContents.executeJavaScript(c, true);
  await win.loadURL(`${srv.url}lenses/_dev/host.html?lens=${lens}&auto=0&theme=${opt('--theme', 'dark')}`);
  await js('HB.ready()');
  const list = urls.split(',');
  await js(`HB.setChain(${JSON.stringify(list)})`);
  const v = +opt('--v', list.length - 1);
  if (v > 0) await js(`HB.load(${v - 1})`);
  if (a.includes('--annotate')) await js('HB.setAnnotate(true)');
  const r = await js(`HB.load(${v})`);
  console.log(JSON.stringify(r.info || r.error));
  await sleep(500);
  if (opt('--eval')) {
    const res = await js(`HB.frame.contentWindow.eval(${JSON.stringify(opt('--eval'))})`);
    if (res !== undefined) console.log('eval ->', JSON.stringify(res));
    await sleep(700);
  }
  let rect;
  if (a.includes('--lens-only')) rect = await js('(() => { const r = HB.frame.getBoundingClientRect(); return {x: Math.round(r.left), y: Math.round(r.top), width: Math.round(r.width), height: Math.round(r.height)}; })()');
  const img = await win.webContents.capturePage(rect);
  fs.mkdirSync(path.dirname(path.resolve(out)), { recursive: true });
  fs.writeFileSync(out, img.toPNG());
  console.log('saved', out);
  await srv.close();
  try { fs.rmSync(path.join(REPO, '.tmp', 'C', 'shot-profile-' + process.pid), { recursive: true, force: true }); } catch { /* still locked */ }
  app.exit(0);
});
