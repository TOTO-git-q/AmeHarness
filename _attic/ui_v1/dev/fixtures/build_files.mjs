// Assemble per-step snapshot folders for the `demo` fixture from the versioned sources in files/ngo/_src.
// Each files/ngo/s<n>/ holds the project as it was after step n, so relative <link>/<script> resolve
// exactly like the kernel's path-style /fs/<sid>/<n>/… URLs.  Run: node ui/dev/fixtures/build_files.mjs
import { mkdirSync, copyFileSync, rmSync, existsSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const src = join(here, 'files', 'ngo', '_src');
// file → { step at which this version appears : source file }
const versions = {
  'NOTES.md': { 0: 'NOTES.v0.md', 7: 'NOTES.v7.md' },
  'index.html': { 1: 'index.v1.html', 3: 'index.v3.html', 6: 'index.v6.html' },
  'style.css': { 1: 'style.v1.css', 3: 'style.v3.css', 4: 'style.v4.css', 5: 'style.v3.css', 7: 'style.v7.css' },
  'app.js': { 2: 'app.v2.js', 6: 'app.v6.js', 8: 'app.v8.js' },
};
const LAST = 8;
for (let n = 0; n <= LAST; n++) {
  const out = join(here, 'files', 'ngo', `s${n}`);
  if (existsSync(out)) rmSync(out, { recursive: true });
  mkdirSync(out, { recursive: true });
  for (const [name, vs] of Object.entries(versions)) {
    const at = Object.keys(vs).map(Number).filter((k) => k <= n).sort((a, b) => b - a)[0];
    if (at != null) copyFileSync(join(src, vs[at]), join(out, name));
  }
}
console.log(`built s0..s${LAST}`);
