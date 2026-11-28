/* harness-board Stage Lens SDK (lens side). Plain script, no build step:
 *   <link rel="stylesheet" href="../_sdk/lens.css">
 *   <script src="../_sdk/lens.js"></script>
 *   HBLens.onLoad(async (msg) => { ...render msg.target.url, diff against msg.prev?.url...; return {anything: 'info'}; });
 *   HBLens.annotate({locator: 'Sheet1!D12', anchor: {sheet: 'Sheet1', cell: 'D12'}, excerpt: '0.0004'});
 * Protocol reference: ARCHITECTURE.md section 5. Every message is {hb:1, type, ...}.
 */
(function () {
  'use strict';
  var segs = location.pathname.split('/').filter(Boolean);
  var LENS = new URLSearchParams(location.search).get('lens') || segs[segs.length - 2] || 'lens';
  var handlers = { load: [], annotations: [], mode: [], focus: [] };
  var current = null;
  var mode = { annotate: false };
  var annotations = [];
  var loadSeq = 0;
  var stateTimer = null;

  function post(type, payload) {
    var msg = { hb: 1, type: type, lens: LENS };
    if (payload) for (var k in payload) msg[k] = payload[k];
    (window.parent || window).postMessage(msg, '*');
  }

  function applyTheme(msg) {
    var root = document.documentElement;
    if (msg.theme) root.setAttribute('data-theme', msg.theme);
    // chrome: "full" (default, standalone debugging) | "compact" (the host already shows name / step / change counts:
    // the shared .lt-* bar keeps only the lens's own controls and folds its informational text into a hover tip)
    root.setAttribute('data-chrome', msg.chrome === 'compact' ? 'compact' : 'full');
    var tokens = msg.tokens || {};
    for (var k in tokens) root.style.setProperty(k.indexOf('--') === 0 ? k : '--' + k, tokens[k]);
    loadChromeFont(tokens);
    watchBars();
  }

  // Token --hb-chrome-font-src (a CSS src, e.g. url("/ui/x.woff2")) registers the first family named in
  // --hb-chrome-font, so the lens chrome can use the host's pixel face. The artefact's own fonts are never touched.
  var fontDone = {};
  function loadChromeFont(tokens) {
    var src = tokens['--hb-chrome-font-src'], fam = tokens['--hb-chrome-font'];
    if (!src || !fam || typeof FontFace !== 'function') return;
    var m = /^\s*["']?([^"',]+)["']?/.exec(fam);
    var name = m && m[1].trim();
    if (!name || fontDone[name + src]) return;
    fontDone[name + src] = true;
    try { var f = new FontFace(name, src); document.fonts.add(f); f.load().catch(function () {}); } catch (e) { /* keep fallback faces */ }
  }

  // compact chrome: informational bits of every .lt-bar (title, step, change counts, size / zoom readouts, and anything
  // marked .lt-info) are hidden by lens.css; their live text becomes the bar's hover tip instead.
  var INFO = '.lt-title, .lt-muted, .lt-chg, .lt-info';
  var barObs = null;
  function barTips() {
    var compact = document.documentElement.getAttribute('data-chrome') === 'compact';
    var bars = document.querySelectorAll('.lt-bar');
    for (var i = 0; i < bars.length; i++) {
      var bar = bars[i];
      if (!compact) { if (bar.hasAttribute('data-hb-tip')) { bar.removeAttribute('title'); bar.removeAttribute('data-hb-tip'); } continue; }
      var parts = [];
      var info = bar.querySelectorAll(INFO);
      for (var j = 0; j < info.length; j++) { var t = (info[j].textContent || '').replace(/\s+/g, ' ').trim(); if (t && t !== '—') parts.push(t); }
      var tip = parts.join(' · ');
      if (bar.getAttribute('title') !== tip) { bar.setAttribute('title', tip); bar.setAttribute('data-hb-tip', '1'); }
    }
  }
  function watchBars() {
    barTips();
    if (barObs || typeof MutationObserver !== 'function') return;
    var pending = false;
    barObs = new MutationObserver(function () { if (pending) return; pending = true; setTimeout(function () { pending = false; barTips(); }, 60); });
    var bars = document.querySelectorAll('.lt-bar');
    for (var i = 0; i < bars.length; i++) barObs.observe(bars[i], { subtree: true, childList: true, characterData: true });
  }

  function emit(kind, arg) {
    var out = [];
    handlers[kind].forEach(function (fn) {
      try { out.push(fn(arg)); } catch (e) { out.push(Promise.reject(e)); }
    });
    return out;
  }

  function here() {
    return { target: current && current.target, step: current && current.step && current.step.n };
  }

  window.addEventListener('message', function (e) {
    // only the host that embeds this lens speaks the stage protocol to it — not the artefact it is showing, not a
    // frame inside it, not some other window
    if (e.source !== window.parent) return;
    var m = e.data;
    if (!m || m.hb !== 1 || typeof m.type !== 'string') return;
    if (m.type === 'stage:load') {
      current = m;
      if (m.mode) mode = { annotate: !!m.mode.annotate };
      document.documentElement.toggleAttribute('data-annotate', !!mode.annotate);
      annotations = m.annotations || [];
      applyTheme(m);
      var mine = ++loadSeq;
      var stepN = m.step ? m.step.n : null;
      Promise.all(emit('load', m)).then(function (infos) {
        if (mine !== loadSeq) return; // a newer load superseded this one
        barTips();
        post('stage:rendered', { ok: true, step: stepN, info: infos.filter(Boolean)[0] || null });
      }, function (err) {
        if (mine !== loadSeq) return;
        console.error('[lens ' + LENS + '] render failed', err);
        post('stage:rendered', { ok: false, step: stepN, error: String((err && err.message) || err) });
      });
    } else if (m.type === 'stage:annotations') {
      annotations = m.annotations || [];
      emit('annotations', annotations);
    } else if (m.type === 'stage:mode') {
      mode = { annotate: !!m.annotate };
      document.documentElement.toggleAttribute('data-annotate', mode.annotate);
      emit('mode', mode);
    } else if (m.type === 'stage:focus') {
      emit('focus', m);
    }
  });

  window.HBLens = {
    id: LENS,
    /** Register the render handler. Called on mount and on every target change; must hot-refresh in place.
     *  Returning (or resolving) reports stage:rendered ok; throwing reports the error to the host. */
    onLoad: function (fn) { handlers.load.push(fn); },
    onAnnotations: function (fn) { handlers.annotations.push(fn); },
    onMode: function (fn) { handlers.mode.push(fn); },
    onFocus: function (fn) { handlers.focus.push(fn); },
    /** Last stage:load message (target, step, prev, state, ...). */
    get current() { return current; },
    get annotations() { return annotations; },
    get annotateMode() { return !!mode.annotate; },
    /** The user pointed at something (no annotation yet). */
    select: function (p) {
      post('stage:select', Object.assign(here(), { locator: p.locator, anchor: p.anchor || null, excerpt: p.excerpt || '' }));
    },
    /** Ask the host to record an annotation at this anchor. `note` optional: the host prompts when absent. */
    annotate: function (p) {
      post('stage:annotate', Object.assign(here(), {
        locator: p.locator, anchor: p.anchor || null, excerpt: p.excerpt || '', note: p.note || '',
      }));
    },
    /** Convenience: annotate when the host's annotate mode is on, otherwise just select. Returns true if annotated. */
    point: function (p) {
      if (mode.annotate) { this.annotate(p); return true; }
      this.select(p);
      return false;
    },
    /** Persist opaque view state (camera, active sheet, device...). Comes back as msg.state on the next load. */
    setState: function (state) {
      clearTimeout(stateTimer);
      stateTimer = setTimeout(function () { post('stage:state', { state: state }); }, 150);
    },
    fetchBytes: function (url) {
      return fetch(url, { cache: 'no-store' }).then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status + ' ' + url);
        return r.arrayBuffer();
      });
    },
    fetchText: function (url) {
      return fetch(url, { cache: 'no-store' }).then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status + ' ' + url);
        return r.text();
      });
    },
    post: post,
  };

  function ready() { post('stage:ready', {}); }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', ready);
  else ready();
})();
