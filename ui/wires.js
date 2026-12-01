// One SVG layer across the whole board: chat head (tree root) -> topology tree -> stage artefacts.
// Rule for every mark drawn here: it must read without a legend, or it is not drawn.
//   · the tree line (2px purple, right angles) is the "统属" structure: parent trunk, a stub into each child;
//   · traffic on a branch uses two lanes: the upper lane carries work out (▶ into the child), the lower lane carries the
//     answer back (◀ into the parent's trunk); 1–3 small dots before the arrow say how often; only a live lane pulses;
//   · a fork leaves its source's trunk on a stepped diagonal with a big diamond at the branch point;
//   · you talking straight to a worker = a green lane from the chat edge (green = your own bubbles);
//   · a parked relay = a stopped block on the return lane, and that block is the "continue" key;
//   · waiting on a workspace lock = amber dashed line to the holder; a node at work = a line into the card of that work
//     on the file rail (the files it made hang under the card).
// Everything comes from DOM rects + store.topology; nothing knows what a seat "is".
import { h, fill, HUMAN, seatHex, cssVar, pathKey } from './util.js';
import { tip } from './tip.js';
import { kv } from './seatviz.js';
import { toast } from './toast.js';

const LW = 2;      // line width
const LANE = 6;    // lane offset from a node's centre line
const s = (tag, attrs, ...kids) => h(tag, attrs, ...kids);

export function initWires(board, store, ui) {
  const svg = s('svg', { id: 'wires', 'shape-rendering': 'crispEdges' });
  const layer = h('div#wire-ui');
  board.prepend(svg);
  board.append(layer);

  function rel(el) {
    const B = board.getBoundingClientRect();
    const r = el.getBoundingClientRect();
    return { x: r.left - B.left, y: r.top - B.top, w: r.width, h: r.height, r: r.right - B.left, b: r.bottom - B.top, cx: r.left - B.left + r.width / 2, cy: Math.round(r.top - B.top + r.height / 2) };
  }
  const P = (pts) => 'M' + pts.map(([x, y]) => `${Math.round(x)},${Math.round(y)}`).join(' L');
  const len = (pts) => pts.slice(1).reduce((a, p, i) => a + Math.abs(p[0] - pts[i][0]) + Math.abs(p[1] - pts[i][1]), 0);

  function line(g, pts, { color, w = LW, dash = null, op = 1, cls = '' } = {}) {
    const p = s('path', { d: P(pts), fill: 'none', stroke: color || cssVar('--ngo-ink-purple'), 'stroke-width': w, 'stroke-linecap': 'square', 'stroke-linejoin': 'miter', class: cls, opacity: op, ...(dash ? { 'stroke-dasharray': dash } : {}) });
    g.append(p);
    return p;
  }
  /** A pixel arrowhead whose tip sits at (x, y). dir: r | l | u | d. */
  function arrow(g, x, y, dir, color, { size = 5, op = 1 } = {}) {
    x = Math.round(x); y = Math.round(y);
    const k = size;
    const pts = { r: [[x, y], [x - k - 1, y - k], [x - k - 1, y + k]], l: [[x, y], [x + k + 1, y - k], [x + k + 1, y + k]],
      d: [[x, y], [x - k, y - k - 1], [x + k, y - k - 1]], u: [[x, y], [x - k, y + k + 1], [x + k, y + k + 1]] }[dir];
    g.append(s('polygon', { points: pts.map((p) => p.join(',')).join(' '), fill: color, opacity: op }));
  }
  /** 1–3 small dots ending `gap` px before (x, y), running away from the arrow (dir = side the arrow points to). */
  function dots(g, x, y, n, color, dir, op = 1) {
    const k = Math.max(0, Math.min(3, n || 0));
    const sx = dir === 'r' ? -1 : 1;
    for (let i = 0; i < k; i++) g.append(s('rect', { x: Math.round(x + sx * (9 + i * 5)) - 1, y: Math.round(y) - 1, width: 3, height: 3, fill: color, opacity: op, class: 'cnt' }));
  }
  /** A flow along a live path: chevrons in the sender's colour that turn with the line (SMIL, stepped). At rest the
   *  first one sits on the last leg, just before the arrow, so even a frozen frame reads "flowing in here". */
  function pulse(g, pts, color, { offset = 0 } = {}) {
    const L = len(pts);
    if (L < 10) return;
    const n = Math.max(4, Math.round(L / 8));
    const kp = Array.from({ length: n + 1 }, (_, i) => (i / n).toFixed(4)).join(';');
    const d = Math.max(1.2, L / 90);
    const count = L > 160 ? 2 : 1;
    const a = pts[pts.length - 2], b = pts[pts.length - 1];
    const lastLeg = Math.abs(b[0] - a[0]) + Math.abs(b[1] - a[1]);
    const rest = clamp01((L - Math.min(lastLeg * 0.55, lastLeg - 14)) / L);
    for (let i = 0; i < count; i++) {
      const ph = (rest + offset * 0 + i * 0.5) % 1;
      const r = s('polygon', { points: '-5,-5 5,0 -5,5', fill: color, stroke: cssVar('--ngo-ink-purple'), 'stroke-width': 2, 'stroke-linejoin': 'miter', class: 'pulse' });
      r.append(s('animateMotion', { path: P(pts), dur: d + 's', begin: (-ph * d).toFixed(2) + 's', repeatCount: 'indefinite', calcMode: 'discrete', keyPoints: kp, keyTimes: kp, rotate: 'auto' }));
      g.append(r);
    }
  }
  const clamp01 = (x) => Math.max(0, Math.min(0.999, x));
  /** Where a horizontal lane crosses another vertical line, that line steps aside (a "jump"), so crossings never fuse. */
  function bridge(g, x, y) { g.append(s('rect', { x: Math.round(x) - 2, y: Math.round(y) - 4, width: 4, height: 8, fill: cssVar('--ngo-body') })); }
  /** The branch point of a fork: a seat-coloured diamond with a purple rim, big enough to read at a glance. */
  function forkDiamond(g, x, y, color, op = 1) {
    const k = 7;
    g.append(s('polygon', { points: `${x},${y - k - 2} ${x + k + 2},${y} ${x},${y + k + 2} ${x - k - 2},${y}`, fill: cssVar('--ngo-ink-purple'), opacity: op }),
      s('polygon', { points: `${x},${y - k + 1} ${x + k - 1},${y} ${x},${y + k - 1} ${x - k + 1},${y}`, fill: color, opacity: op }));
  }

  const heldNodes = new Map();
  const seenHeld = new Set();
  function clearHeld() {
    for (const [hk, node] of heldNodes) { node.k.remove(); heldNodes.delete(hk); }
  }
  function draw() {
    const B = board.getBoundingClientRect();
    svg.setAttribute('width', B.width); svg.setAttribute('height', B.height);
    svg.setAttribute('viewBox', `0 0 ${B.width} ${B.height}`);
    seenHeld.clear();
    const ink = cssVar('--ngo-ink-purple');
    const amber = cssVar('--ngo-amber');
    const green = cssVar('--ngo-ok');
    const T = store.topology;
    const topoCol = document.getElementById('topo');
    const headEl = document.getElementById('root-node');
    const tv = ui.topo?.scroll;
    if (!topoCol || !headEl || !tv || board.classList.contains('solo-chat') || board.classList.contains('topo-hidden') || !topoCol.offsetWidth) { fill(svg); clearHeld(); return; }
    const topo = rel(topoCol), head = rel(headEl), view = rel(tv);
    // a folded stage has no artefact rail on show: no lines run into it
    const folded = board.classList.contains('stage-collapsed');
    const rail = !folded && ui.stage?.rail && ui.stage.rail.offsetWidth ? rel(ui.stage.rail) : null;
    const focus = ui.topo.hover || ui.topo.selected || null;
    const G = ui.topo.gutter || 44;

    const defs = s('defs',
      s('clipPath', { id: 'clip-tree' },
        s('rect', { x: head.r, y: head.y, width: Math.max(0, topo.x + G - head.r), height: Math.max(0, view.y - head.y) }),
        s('rect', { x: topo.x, y: view.y, width: Math.max(0, topo.w), height: Math.max(0, view.h) })),
      rail ? s('clipPath', { id: 'clip-rail' }, s('rect', { x: topo.x, y: view.y, width: Math.max(0, topo.w + 1), height: Math.max(0, view.h) }), s('rect', { x: topo.r - 2, y: rail.y, width: Math.max(0, rail.r - topo.r + 4), height: Math.max(0, rail.h) })) : null);
    const gTree = s('g', { 'clip-path': 'url(#clip-tree)', class: 'w-tree' });
    const gLane = s('g', { 'clip-path': 'url(#clip-tree)', class: 'w-lane' });
    const gArt = s('g', { 'clip-path': rail ? 'url(#clip-rail)' : null, class: 'w-art' });
    fill(svg, defs, gArt, gTree, gLane);

    // node rects
    const nodes = new Map();
    for (const el of ui.topo.tree.querySelectorAll('.node')) {
      const r = rel(el);
      nodes.set(el.dataset.seat, { ...r, depth: Number(el.dataset.depth || 0), via: el.dataset.via, el });
    }
    const order = ui.topo.order || [];
    const rootId = store.root;
    const edges = T.edges || [];
    const E = (kind, from, to) => edges.find((e) => e.kind === kind && e.from === from && e.to === to);
    const inView = (y) => y > view.y + 2 && y < view.b - 2;
    const dimOp = (a, b) => (focus && a !== focus && b !== focus ? 0.22 : 1);
    const wOf = (a, b) => (focus && (a === focus || b === focus) ? 3 : LW);
    const parentOf = new Map(order.map((it) => [it.id, it.parent]));
    const isAncestor = (a, b) => { let p = parentOf.get(b); for (let i = 0; i < 50 && p != null; i++) { if (p === a) return true; p = parentOf.get(p); } return false; };

    // ---------------------------------------------------------------- trunks
    const trunkX = (pid) => (pid === rootId ? topo.x + 14 : nodes.get(pid) ? nodes.get(pid).x + 12 : topo.x + 14);
    const trunkTop = (pid) => (pid === rootId ? head.cy : nodes.get(pid) ? nodes.get(pid).b : head.cy);
    const kidsOf = new Map();
    for (const it of order) { if (!kidsOf.has(it.parent)) kidsOf.set(it.parent, []); kidsOf.get(it.parent).push(it); }
    const verticals = []; // [x, y0, y1] of every trunk, for bridges
    const laneJobs = [];  // horizontal lanes drawn after all trunks (so their jumps sit on top)

    if (kidsOf.get(rootId)?.length) line(gTree, [[head.r, head.cy], [trunkX(rootId), head.cy]], { color: ink, op: focus && focus !== rootId && !kidsOf.get(rootId).some((k) => k.id === focus) ? 0.22 : 1 });
    for (const [pid, kids] of kidsOf) {
      if (!nodes.get(pid) && pid !== rootId) continue;
      const tx = trunkX(pid), ty = trunkTop(pid);
      let bottom = ty;
      for (const k of kids) {
        const n = nodes.get(k.id);
        if (!n) continue;
        const op = dimOp(pid, k.id);
        const col = seatHex(k.id);
        if (k.via === 'fork') {
          // stepped diagonal off the source's trunk, then into the fork's top edge
          const yb = n.y - 22;
          const pts = [[tx, yb]];
          for (let i = 1; i <= 3; i++) { pts.push([tx + i * 4, yb + (i - 1) * 4]); pts.push([tx + i * 4, yb + i * 4]); }
          const ex = n.x + 14;
          pts.push([ex, yb + 12], [ex, n.y]);
          line(gTree, pts, { color: ink, op, w: wOf(pid, k.id) });
          bottom = Math.max(bottom, yb);
          laneJobs.push(() => forkDiamond(gLane, tx, yb, seatHex(pid), op));
        } else {
          bottom = Math.max(bottom, n.cy + (E('reply', k.id, pid) ? LANE : 0));
        }
        // traffic between this parent and child (lanes), or a plain stub
        const dsp = E('dispatch', pid, k.id), rep = E('reply', k.id, pid);
        if (k.via !== 'fork' && !dsp && !rep) line(gTree, [[tx, n.cy], [n.x - 1, n.cy]], { color: ink, op, w: wOf(pid, k.id) });
        if (dsp || rep) laneJobs.push(() => lanes(pid, k.id, tx, ty, n, dsp, rep, op, false));
      }
      const fk = kids.find((k) => k.id === focus);
      verticals.push([tx, ty, bottom]);
      line(gTree, [[tx, ty], [tx, bottom]], { color: ink, op: focus && focus !== pid && !fk ? 0.22 : 1, w: focus === pid ? 3 : LW });
      if (fk && nodes.get(fk.id)) line(gTree, [[tx, ty], [tx, nodes.get(fk.id).cy]], { color: ink, w: 3 });
    }

    /** Work out (▶) on the upper lane, answers back (◀) on the lower lane. `far`: the sender is an ancestor further up. */
    function lanes(from, to, tx, ty, n, dsp, rep, op, far) {
      const yD = n.cy - LANE, yR = n.cy + LANE;
      const crossings = (y) => verticals.filter(([vx, a, b]) => vx > tx + 3 && vx < n.x - 3 && y > a && y < b);
      if (dsp) {
        for (const [vx] of crossings(yD)) bridge(gLane, vx, yD);
        line(gLane, [[tx, yD], [n.x - 2, yD]], { color: ink, op, w: wOf(from, to) });
        arrow(gLane, n.x - 1, yD, 'r', ink, { op });
        dots(gLane, n.x - 1, yD, dsp.count, seatHex(from), 'r', op);
        if (dsp.live) pulse(gLane, [[tx, ty + 2], [tx, yD], [n.x - 1, yD]], seatHex(from));
      }
      if (rep) {
        for (const [vx] of crossings(yR)) bridge(gLane, vx, yR);
        line(gLane, [[n.x - 1, yR], [tx + 2, yR]], { color: ink, op, w: wOf(from, to) });
        arrow(gLane, tx + 1, yR, 'l', ink, { op });
        dots(gLane, tx + 1, yR, rep.count, seatHex(to), 'l', op);
        if (rep.live) pulse(gLane, [[n.x - 1, yR], [tx, yR], [tx, ty + 2]], seatHex(to), { offset: 0.5 });
        if (rep.held && inView(yR)) heldKey(rep, Math.round((tx + n.x) / 2), yR);
      }
      void far;
    }

    // ancestors (e.g. the root) dispatching to a deeper seat: their own lanes, jumping over the trunks in between
    for (const it of order) {
      const n = nodes.get(it.id);
      if (!n) continue;
      for (const e of edges) {
        if (e.kind !== 'dispatch' || e.to !== it.id || e.from === it.parent || e.from === HUMAN) continue;
        if (e.from !== rootId && !isAncestor(e.from, it.id)) continue;
        const tx = trunkX(e.from), ty = trunkTop(e.from);
        const rep = E('reply', it.id, e.from);
        const low = rep ? n.cy + LANE : n.cy - LANE; // the trunk reaches down to this seat's lowest lane
        const v = verticals.find((x) => x[0] === tx);
        if (v) v[2] = Math.max(v[2], low); else verticals.push([tx, ty, low]);
        line(gTree, [[tx, ty], [tx, low]], { color: ink, op: dimOp(e.from, it.id) });
        laneJobs.push(() => lanes(e.from, it.id, tx, ty, n, e, rep, dimOp(e.from, it.id), true));
      }
    }

    // you -> a worker directly: a green lane from the chat edge (your bubbles are green)
    for (const e of edges) {
      if (e.kind !== 'dispatch' || e.from !== HUMAN || e.to === rootId) continue;
      const n = nodes.get(e.to);
      if (!n || !inView(n.y + 8)) continue;
      const y = n.y + 8;
      const op = focus && focus !== e.to ? 0.25 : 1;
      laneJobs.push(() => {
        for (const [vx, a, b] of verticals) if (vx > topo.x + 3 && vx < n.x - 3 && y > a && y < b) bridge(gLane, vx, y);
        line(gLane, [[topo.x + 1, y], [n.x - 2, y]], { color: green, op, w: focus === e.to ? 3 : LW });
        arrow(gLane, n.x - 1, y, 'r', green, { op });
        dots(gLane, n.x - 1, y, e.count, green, 'r', op);
        if (e.live) pulse(gLane, [[topo.x + 1, y], [n.x - 1, y]], green);
      });
    }
    for (const job of laneJobs) job();

    // ---------------------------------------------------------------- right-hand gutter: cross traffic between non-kin, lock waits
    let lane = 0;
    const cardR = Math.max(...[...nodes.values()].map((n) => n.r), topo.x + 40);
    const gutterX = (k) => cardR + 8 + (k % 3) * 7;
    const kin = (a, b) => a === b || isAncestor(a, b) || isAncestor(b, a) || a === rootId || b === rootId || a === HUMAN || b === HUMAN;
    const bracket = (a, b, x, yoA, yoB) => [[a.r, a.cy + yoA], [x, a.cy + yoA], [x, b.cy + yoB], [b.r + 1, b.cy + yoB]];
    for (const e of edges) {
      if (e.kind !== 'dispatch' || kin(e.from, e.to)) continue;
      const a = nodes.get(e.from), b = nodes.get(e.to);
      if (!a || !b) continue;
      const x = gutterX(lane++);
      const pts = bracket(a, b, x, -LANE, -LANE);
      const op = dimOp(e.from, e.to);
      line(gLane, pts, { color: ink, op, w: wOf(e.from, e.to) });
      arrow(gLane, b.r + 1, b.cy - LANE, 'l', ink, { op });
      dots(gLane, b.r + 1, b.cy - LANE, e.count, seatHex(e.from), 'l', op);
      if (e.live) pulse(gLane, pts, seatHex(e.from));
    }
    for (const e of edges) {
      if (e.kind !== 'reply' || kin(e.from, e.to) || !(e.held || e.live)) continue;
      const a = nodes.get(e.from), b = nodes.get(e.to);
      if (!a || !b) continue;
      const x = gutterX(lane++);
      const pts = bracket(a, b, x, LANE, LANE);
      line(gLane, pts, { color: ink, op: dimOp(e.from, e.to) });
      arrow(gLane, b.r + 1, b.cy + LANE, 'l', ink);
      if (e.live) pulse(gLane, pts, seatHex(e.from), { offset: 0.5 });
      if (e.held) heldKey(e, x, Math.round((a.cy + b.cy) / 2));
    }
    for (const sd of T.seats || []) {
      if (!sd.waiting_on) continue;
      const a = nodes.get(sd.id);
      if (!a) continue;
      const holder = sd.waiting_on.session && sd.waiting_on.session !== store.sid ? null : nodes.get(sd.waiting_on.seat);
      const x = gutterX(lane++);
      const op = focus && focus !== sd.id && focus !== sd.waiting_on.seat ? 0.3 : 1;
      if (holder) {
        line(gLane, bracket(a, holder, x, 0, 0), { color: amber, dash: '4 3', op, w: wOf(sd.id, sd.waiting_on.seat) });
        arrow(gLane, holder.r + 1, holder.cy, 'l', amber, { op });
      } else {
        line(gLane, [[a.r, a.cy], [x, a.cy], [x, view.y + 8]], { color: amber, dash: '4 3', op });
        arrow(gLane, x, view.y + 4, 'u', amber, { op });
      }
    }

    // ---------------------------------------------------------------- node -> the work card its files hang under (live always; the focused seat: all of its own)
    if (rail) {
      const bySeat = new Map();
      for (const el of ui.stage.rail.querySelectorAll('.task-h')) {
        const who = el.dataset.seat;
        const live = el.classList.contains('live');
        if (!who || !(live || focus === who)) continue;
        const chip = rel(el);
        if (chip.b < rail.y || chip.y > rail.b) continue;
        const g = bySeat.get(who) || { live: false, chips: [] };
        g.live = g.live || live; g.chips.push(chip);
        bySeat.set(who, g);
      }
      let alane = 0;
      for (const [sid, g] of bySeat) {
        const n = nodes.get(sid);
        if (!n || !inView(n.cy)) continue;
        const x = topo.r - 8 - (alane++ % 3) * 6;
        const yA = n.cy;
        const col = seatHex(sid);
        const w = focus === sid ? 3 : LW, op = focus && focus !== sid ? 0.3 : 1;
        const ys = g.chips.map((c) => c.cy);
        line(gArt, [[n.r, yA], [x, yA]], { color: ink, w, op });
        line(gArt, [[x, Math.min(yA, ...ys)], [x, Math.max(yA, ...ys)]], { color: ink, w, op });
        for (const c of g.chips) {
          line(gArt, [[x, c.cy], [c.x - 2, c.cy]], { color: ink, w, op });
          arrow(gArt, c.x - 1, c.cy, 'r', ink, { op });
          if (g.live) pulse(gArt, [[n.r, yA], [x, yA], [x, c.cy], [c.x - 1, c.cy]], col);
        }
      }
    }
    // a hovered decision -> the artefact it points at (its numbered pin is drawn there by the lens)
    if (rail && ui.anchorLink) {
      const be = ui.topo.tree.querySelector(`.badge[data-seq="${ui.anchorLink.seq}"]`);
      const ce = [...ui.stage.rail.querySelectorAll('[data-path]')].find((el) => el.dataset.path && pathKey(el.dataset.path) === pathKey(ui.anchorLink.path || ''));
      if (be && ce) {
        const b = rel(be), c = rel(ce);
        const pink = cssVar('--ngo-pink-d');
        const x = topo.r - 24;
        line(gArt, [[b.r, b.cy], [x, b.cy], [x, c.cy], [c.x - 2, c.cy]], { color: pink, w: 3, dash: '6 4' });
        arrow(gArt, c.x - 1, c.cy, 'r', pink, { size: 6 });
      }
    }
    for (const [hk, node] of heldNodes) {
      if (!seenHeld.has(hk)) { node.k.remove(); heldNodes.delete(hk); }
    }
  }

  /** A relay parked on this line: the stopped block itself is the "continue" key. */
  function heldKey(e, x, y) {
    const key = `${e.from}|${e.to}|${e.seq ?? ''}`;
    seenHeld.add(key);
    let rec = heldNodes.get(key);
    if (!rec) {
      const k = h('button.held-key', { dataset: { from: e.from, to: e.to } }, h('span.tri'));
      rec = { k, edge: e };
      tip(k, () => kv([['run', rec.edge.to], ['reply', rec.edge.seq != null ? '#' + rec.edge.seq : '—'], ['turn', rec.edge.turn || '—']], '继续'));
      k.onclick = async (ev) => {
        ev.stopPropagation();
        if (store.archived || k.disabled) return;
        k.disabled = true;
        try { await store.api.run(rec.edge.to, { trigger: rec.edge.seq }); await store.refreshState(); }
        catch (err) { toast(err.message, 'bad'); k.disabled = false; }
      };
      layer.append(k);
      heldNodes.set(key, rec);
    }
    rec.edge = e;
    rec.k.style.left = x - 9 + 'px';
    rec.k.style.top = y - 9 + 'px';
    rec.k.style.setProperty('--seat', seatHex(e.from));
  }

  new ResizeObserver(() => ui.wires()).observe(board);
  window.addEventListener('resize', () => ui.wires());
  return draw;
}
