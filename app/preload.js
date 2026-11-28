// Exposes the one shell capability the workbench uses: capture a rectangle of the window (stage anchors carry a
// picture of what was pointed at, so the model can actually see the annotated spot). Browsers simply lack it.
'use strict';
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('hbShell', {
  /** rect in CSS pixels of the window: {x,y,width,height} -> Uint8Array PNG bytes */
  capture: (rect) => ipcRenderer.invoke('hb:capture', rect),
  /** Native OS folder picker: {title?, defaultPath?} -> absolute path string | null */
  pickDirectory: (opts) => ipcRenderer.invoke('hb:pickDir', opts || {}),
  platform: process.platform,
  /** true only in the shell's own automated runs (--shot / --selftest): the page may then expose its test hooks.
   *  Decided by the shell's launch arguments; nothing a page or an artefact does can turn it on. */
  headless: process.argv.includes('--hb-headless'),
});
