// Minimal static server for developing Stage Lenses on their own (no hub needed).
//   node lenses/_dev/serve.mjs [--port 47900|0] [--root <dir>]
// Maps the repo root to "/", serves correct MIME types, supports Range, never caches
// (lenses hot-refresh the same URL with a step query). Prints "listening http://127.0.0.1:<port>/".
// Also importable: `const {startServer} = await import('./serve.mjs'); const s = await startServer({port: 0});`
import { createServer } from 'node:http';
import { createReadStream, statSync, readdirSync } from 'node:fs';
import { join, extname, resolve, dirname, sep } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const HERE = dirname(fileURLToPath(import.meta.url));
const REPO = resolve(HERE, '..', '..');

const MIME = {
  '.html': 'text/html; charset=utf-8', '.htm': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8', '.mjs': 'text/javascript; charset=utf-8', '.cjs': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8', '.json': 'application/json; charset=utf-8', '.map': 'application/json',
  '.txt': 'text/plain; charset=utf-8', '.md': 'text/markdown; charset=utf-8', '.csv': 'text/csv; charset=utf-8',
  '.tsv': 'text/tab-separated-values; charset=utf-8', '.py': 'text/x-python; charset=utf-8', '.r': 'text/plain; charset=utf-8',
  '.ts': 'text/plain; charset=utf-8', '.yaml': 'text/yaml; charset=utf-8', '.yml': 'text/yaml; charset=utf-8',
  '.toml': 'text/plain; charset=utf-8', '.sh': 'text/plain; charset=utf-8', '.ps1': 'text/plain; charset=utf-8',
  '.sql': 'text/plain; charset=utf-8', '.xml': 'application/xml; charset=utf-8',
  '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.gif': 'image/gif', '.webp': 'image/webp',
  '.svg': 'image/svg+xml', '.ico': 'image/x-icon', '.bmp': 'image/bmp',
  '.pdf': 'application/pdf', '.wasm': 'application/wasm',
  '.woff': 'font/woff', '.woff2': 'font/woff2', '.ttf': 'font/ttf', '.otf': 'font/otf',
  '.bcmap': 'application/octet-stream', '.pfb': 'application/octet-stream',
  '.glb': 'model/gltf-binary', '.gltf': 'model/gltf+json', '.obj': 'text/plain; charset=utf-8',
  '.stl': 'model/stl', '.bin': 'application/octet-stream',
  '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  '.xlsm': 'application/vnd.ms-excel.sheet.macroEnabled.12',
  '.pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
};

function send(res, code, body, type = 'text/plain; charset=utf-8') {
  res.writeHead(code, { 'Content-Type': type, 'Cache-Control': 'no-store' });
  res.end(body);
}

function handler(root) {
  return (req, res) => {
    let rel;
    try { rel = decodeURIComponent(new URL(req.url, 'http://x').pathname); } catch { return send(res, 400, 'bad url'); }
    let file = resolve(root, '.' + rel);
    if (file !== root && !file.startsWith(root + sep)) return send(res, 403, 'forbidden');
    let st;
    try { st = statSync(file); } catch { return send(res, 404, 'not found: ' + rel); }
    if (st.isDirectory()) {
      try { st = statSync(join(file, 'index.html')); file = join(file, 'index.html'); } catch { st = null; }
    }
    if (!st) {
      const items = readdirSync(file, { withFileTypes: true })
        .map((d) => `<li><a href="${encodeURI(rel.replace(/\/?$/, '/') + d.name)}${d.isDirectory() ? '/' : ''}">${d.name}${d.isDirectory() ? '/' : ''}</a></li>`).join('');
      return send(res, 200, `<!doctype html><meta charset="utf-8"><title>${rel}</title><ul>${items}</ul>`, MIME['.html']);
    }
    const type = MIME[extname(file).toLowerCase()] || 'application/octet-stream';
    const headers = { 'Content-Type': type, 'Cache-Control': 'no-store', 'Accept-Ranges': 'bytes', 'Last-Modified': st.mtime.toUTCString() };
    const range = /^bytes=(\d*)-(\d*)$/.exec(req.headers.range || '');
    if (range && (range[1] || range[2])) {
      let start = range[1] ? +range[1] : Math.max(0, st.size - +range[2]);
      let end = range[1] && range[2] ? Math.min(+range[2], st.size - 1) : st.size - 1;
      if (start > end || start >= st.size) {
        res.writeHead(416, { 'Content-Range': `bytes */${st.size}` });
        return res.end();
      }
      res.writeHead(206, { ...headers, 'Content-Range': `bytes ${start}-${end}/${st.size}`, 'Content-Length': end - start + 1 });
      if (req.method === 'HEAD') return res.end();
      return createReadStream(file, { start, end }).pipe(res);
    }
    res.writeHead(200, { ...headers, 'Content-Length': st.size });
    if (req.method === 'HEAD') return res.end();
    createReadStream(file).pipe(res);
  };
}

export function startServer({ port = 0, root = REPO, host = '127.0.0.1' } = {}) {
  return new Promise((ok, fail) => {
    const server = createServer(handler(resolve(root)));
    server.on('error', fail);
    server.listen(port, host, () => {
      const p = server.address().port;
      ok({ server, port: p, url: `http://${host}:${p}/`, close: () => new Promise((r) => { server.close(() => r()); server.closeAllConnections(); setTimeout(r, 1000); }) });
    });
  });
}

if (import.meta.url === pathToFileURL(process.argv[1] || '').href) {
  const args = process.argv.slice(2);
  const opt = (k, d) => { const i = args.indexOf(k); return i >= 0 ? args[i + 1] : d; };
  const { url } = await startServer({ port: +opt('--port', 47900), root: opt('--root', REPO) });
  console.log('listening ' + url);
  console.log('playground: ' + url + 'lenses/_dev/host.html');
}
