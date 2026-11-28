// Copies browser-ready builds from node_modules into lenses/_vendor/ so lenses stay plain static files
// (any static server can host them; no bundler, no CDN). Re-run after `npm install`: `node tools/vendor.mjs`.
// To give a lens a new library: add an entry here, or just drop files into lenses/_vendor/ by hand.
import { cpSync, mkdirSync, existsSync, rmSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const nm = join(root, 'node_modules');
const out = join(root, 'lenses', '_vendor');

const COPIES = [
  ['three/build', 'three/build'],
  ['three/examples/jsm', 'three/examples/jsm'],
  ['jszip/dist/jszip.min.js', 'jszip/jszip.min.js'],
  ['docx-preview/dist/docx-preview.min.js', 'docx-preview/docx-preview.min.js'],
  ['docx-preview/dist/docx-preview.min.mjs', 'docx-preview/docx-preview.min.mjs'],
  ['xlsx/dist/xlsx.full.min.js', 'xlsx/xlsx.full.min.js'],
  ['pdfjs-dist/build/pdf.min.mjs', 'pdfjs/pdf.min.mjs'],
  ['pdfjs-dist/build/pdf.worker.min.mjs', 'pdfjs/pdf.worker.min.mjs'],
  ['pdfjs-dist/cmaps', 'pdfjs/cmaps'],
  ['pdfjs-dist/standard_fonts', 'pdfjs/standard_fonts'],
  // pdf.js v6 modern build needs Chromium >= 140 (Uint8Array#toHex); Electron 33 is Chromium 130 -> legacy build (Opus C)
  ['pdfjs-dist/legacy/build/pdf.min.mjs', 'pdfjs/legacy/pdf.min.mjs'],
  ['pdfjs-dist/legacy/build/pdf.worker.min.mjs', 'pdfjs/legacy/pdf.worker.min.mjs'],
  ['pdfjs-dist/wasm', 'pdfjs/wasm'],
  ['pdfjs-dist/iccs', 'pdfjs/iccs'],
];

let n = 0;
for (const [from, to] of COPIES) {
  const src = join(nm, from);
  const dst = join(out, to);
  if (!existsSync(src)) { console.warn('skip (missing):', from); continue; }
  rmSync(dst, { recursive: true, force: true });
  mkdirSync(dirname(dst), { recursive: true });
  cpSync(src, dst, { recursive: true });
  n++;
}
console.log(`vendored ${n}/${COPIES.length} entries -> ${out}`);
