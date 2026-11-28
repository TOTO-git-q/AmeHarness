// three-stage — Stage Lens for live Three.js scenes (.scene.js / .scene.json) and model files (.glb .gltf .obj .stl).
// Everything (loading, diffing against the previous version, picking, pins) happens here in the browser.
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { RoomEnvironment } from 'three/addons/environments/RoomEnvironment.js';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { DRACOLoader } from 'three/addons/loaders/DRACOLoader.js';
import { OBJLoader } from 'three/addons/loaders/OBJLoader.js';
import { STLLoader } from 'three/addons/loaders/STLLoader.js';
import { MeshoptDecoder } from 'three/addons/libs/meshopt_decoder.module.js';
import { LineSegments2 } from 'three/addons/lines/LineSegments2.js';
import { LineSegmentsGeometry } from 'three/addons/lines/LineSegmentsGeometry.js';
import { LineMaterial } from 'three/addons/lines/LineMaterial.js';
import { toCreasedNormals } from 'three/addons/utils/BufferGeometryUtils.js';

const $ = (id) => document.getElementById(id);
const view = $('ts-view');
const canvas = $('ts-gl');
const LIGHTS = '__hb_lights';

// ---------------------------------------------------------------------------------------------------------------
// renderer, camera, controls, helper scene (grid + diff outlines), axes gizmo
// ---------------------------------------------------------------------------------------------------------------
const renderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: true, preserveDrawingBuffer: true });
renderer.setPixelRatio(Math.min(2, window.devicePixelRatio || 1));
renderer.setClearColor(0x000000, 0);
renderer.outputColorSpace = THREE.SRGBColorSpace;
renderer.toneMapping = THREE.NeutralToneMapping;
renderer.toneMappingExposure = 1.0;
renderer.shadowMap.enabled = true;
renderer.shadowMap.type = THREE.PCFShadowMap;

const camera = new THREE.PerspectiveCamera(45, 1, 0.01, 2000);
camera.position.set(4, 3, 5);
const controls = new OrbitControls(camera, canvas);
controls.enableDamping = true;
controls.dampingFactor = 0.12;
controls.screenSpacePanning = true;

const pmrem = new THREE.PMREMGenerator(renderer);
const studioEnv = pmrem.fromScene(new RoomEnvironment(), 0.04).texture;

const helper = new THREE.Scene(); // never affected by display-mode overrides
const grid = makeGrid();
helper.add(grid.mesh);
const outlines = new THREE.Group();
helper.add(outlines);

const gizmo = makeGizmo();

let userScene = new THREE.Scene();
let handle = null;           // {update, dispose} returned by a .scene.js module
let updateBroken = false;
let bounds = { center: new THREE.Vector3(), radius: 1, min: new THREE.Vector3(-1, 0, -1) };
let preset = 'studio';
let mode = 'solid';
let highlight = true;
let lastName = null;
let loadToken = 0;
let curSigs = new Map();
let diff = { added: [], changed: [], removed: [], nav: [] };
let navIdx = -1;
let flight = null;           // camera animation
let hlStart = 0;
const prevCache = new Map(); // prev url -> Map(key -> signature)
const overrideNormal = new THREE.MeshNormalMaterial();
const overrideWire = new THREE.MeshBasicMaterial({ wireframe: true, color: 0x9aa4b5 });

// ---------------------------------------------------------------------------------------------------------------
// infinite-feel grid: one big quad that follows the camera, lines computed in the shader, faded with distance
// ---------------------------------------------------------------------------------------------------------------
function makeGrid() {
  const mat = new THREE.ShaderMaterial({
    transparent: true, depthWrite: false, side: THREE.DoubleSide,
    extensions: { derivatives: true },
    uniforms: {
      uColor: { value: new THREE.Color(0x8b93a3) }, uCell: { value: 1 }, uFade: { value: 40 },
      uCam: { value: new THREE.Vector3() }, uOpacity: { value: 0.55 },
      uAxisX: { value: new THREE.Color(0xe5484d) }, uAxisZ: { value: new THREE.Color(0x3e7bfa) },
    },
    vertexShader: `varying vec3 vW; void main(){ vec4 w = modelMatrix * vec4(position, 1.0); vW = w.xyz; gl_Position = projectionMatrix * viewMatrix * w; }`,
    fragmentShader: `
      uniform vec3 uColor; uniform float uCell; uniform float uFade; uniform vec3 uCam; uniform float uOpacity;
      uniform vec3 uAxisX; uniform vec3 uAxisZ; varying vec3 vW;
      float line(vec2 p, float s, float w){ vec2 r = p / s; vec2 g = abs(fract(r - 0.5) - 0.5) / (fwidth(r) * w); return 1.0 - min(min(g.x, g.y), 1.0); }
      void main(){
        float d = distance(uCam.xz, vW.xz);
        float fade = pow(clamp(1.0 - d / uFade, 0.0, 1.0), 2.2);
        float minor = line(vW.xz, uCell, 1.0) * 0.45;
        float major = line(vW.xz, uCell * 10.0, 1.4);
        float a = max(minor, major);
        vec3 col = uColor;
        vec2 fw = fwidth(vW.xz) * 1.6;
        float ax = 1.0 - min(abs(vW.z) / fw.y, 1.0);   // x axis (z = 0)
        float az = 1.0 - min(abs(vW.x) / fw.x, 1.0);   // z axis (x = 0)
        if (ax > 0.0) { col = mix(col, uAxisX, ax); a = max(a, ax); }
        if (az > 0.0) { col = mix(col, uAxisZ, az); a = max(a, az); }
        a *= fade * uOpacity;
        if (a < 0.003) discard;
        gl_FragColor = vec4(col, a);
        #include <colorspace_fragment>
      }`,
  });
  const mesh = new THREE.Mesh(new THREE.PlaneGeometry(1, 1), mat);
  mesh.rotation.x = -Math.PI / 2;
  mesh.renderOrder = -1;
  mesh.frustumCulled = false;
  return {
    mesh,
    update() {
      const fade = Math.max(bounds.radius * 9, camera.position.distanceTo(controls.target) * 4);
      mat.uniforms.uFade.value = fade;
      mat.uniforms.uCam.value.copy(camera.position);
      mesh.scale.set(fade * 2.2, fade * 2.2, 1);
      mesh.position.set(camera.position.x, bounds.min.y - bounds.radius * 0.0015, camera.position.z);
    },
    setCell(s) { mat.uniforms.uCell.value = s; },
    setColor(c, op) { mat.uniforms.uColor.value.set(c); mat.uniforms.uOpacity.value = op; },
  };
}

// ---------------------------------------------------------------------------------------------------------------
// axes gizmo (bottom-left, own scene + ortho camera, drawn with scissor)
// ---------------------------------------------------------------------------------------------------------------
function makeGizmo() {
  const scene = new THREE.Scene();
  const cam = new THREE.OrthographicCamera(-1.55, 1.55, 1.55, -1.55, 0.1, 10);
  const axes = [['X', 0xe5484d, [1, 0, 0]], ['Y', 0x46a758, [0, 1, 0]], ['Z', 0x3e7bfa, [0, 0, 1]]];
  const disc = new THREE.Mesh(new THREE.CircleGeometry(1.5, 48), new THREE.MeshBasicMaterial({ color: 0x000000, transparent: true, opacity: 0.18, depthWrite: false }));
  scene.add(disc);
  for (const [label, color, dir] of axes) {
    const v = new THREE.Vector3(...dir);
    const shaft = new THREE.Mesh(new THREE.CylinderGeometry(0.045, 0.045, 0.85, 10), new THREE.MeshBasicMaterial({ color }));
    shaft.position.copy(v.clone().multiplyScalar(0.425));
    shaft.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), v);
    scene.add(shaft);
    const tip = new THREE.Mesh(new THREE.SphereGeometry(0.24, 16, 12), new THREE.MeshBasicMaterial({ color }));
    tip.position.copy(v.clone().multiplyScalar(1.0));
    scene.add(tip);
    const neg = new THREE.Mesh(new THREE.SphereGeometry(0.11, 12, 8), new THREE.MeshBasicMaterial({ color, transparent: true, opacity: 0.45 }));
    neg.position.copy(v.clone().multiplyScalar(-0.8));
    scene.add(neg);
    const c = document.createElement('canvas');
    c.width = c.height = 64;
    const g = c.getContext('2d');
    g.fillStyle = '#fff';
    g.font = 'bold 40px Segoe UI, sans-serif';
    g.textAlign = 'center';
    g.textBaseline = 'middle';
    g.fillText(label, 32, 35);
    const tex = new THREE.CanvasTexture(c);
    tex.colorSpace = THREE.SRGBColorSpace;
    const sp = new THREE.Sprite(new THREE.SpriteMaterial({ map: tex, depthTest: false }));
    sp.position.copy(tip.position);
    sp.scale.set(0.44, 0.44, 1);
    sp.renderOrder = 2;
    scene.add(sp);
  }
  return {
    render() {
      const size = 92, pad = 10;
      cam.position.copy(camera.position).sub(controls.target).normalize().multiplyScalar(4);
      cam.up.copy(camera.up);
      cam.lookAt(0, 0, 0);
      disc.quaternion.copy(cam.quaternion);
      renderer.setScissorTest(true);
      renderer.setViewport(pad, pad, size, size);
      renderer.setScissor(pad, pad, size, size);
      renderer.clearDepth();
      renderer.render(scene, cam);
      renderer.setScissorTest(false);
      const w = view.clientWidth, h = view.clientHeight;
      renderer.setViewport(0, 0, w, h);
    },
  };
}

// ---------------------------------------------------------------------------------------------------------------
// light presets (a group inside the user scene, excluded from stats / diff / picking)
// ---------------------------------------------------------------------------------------------------------------
function applyPreset(scene = userScene) {
  let group = scene.getObjectByName(LIGHTS);
  if (!group) { group = new THREE.Group(); group.name = LIGHTS; scene.add(group); }
  for (const c of [...group.children]) {
    group.remove(c);
    if (c.isMesh) { c.geometry.dispose(); c.material.dispose(); } else if (c.dispose) c.dispose();
    if (c.shadow && c.shadow.map) c.shadow.map.dispose();
  }
  const c = bounds.center, r = Math.max(bounds.radius, 0.01);
  const at = (x, y, z) => new THREE.Vector3(x, y, z).multiplyScalar(r * 2.2).add(c);
  const dir = (color, intensity, pos, shadow) => {
    const l = new THREE.DirectionalLight(color, intensity);
    l.position.copy(pos);
    l.target.position.copy(c);
    group.add(l, l.target);
    if (shadow) {
      l.castShadow = true;
      l.shadow.mapSize.set(2048, 2048);
      const s = l.shadow.camera;
      s.left = s.bottom = -r * 1.3; s.right = s.top = r * 1.3; s.near = r * 0.05; s.far = r * 8;
      s.updateProjectionMatrix();
      l.shadow.bias = -0.0004;
      l.shadow.normalBias = 0.02 * r;
    }
    return l;
  };
  const catcher = (opacity) => {
    // invisible ground that only receives shadows, so models don't float
    const m = new THREE.Mesh(new THREE.PlaneGeometry(r * 12, r * 12), new THREE.ShadowMaterial({ opacity, depthWrite: false }));
    m.rotation.x = -Math.PI / 2;
    m.position.set(c.x, bounds.min.y - r * 0.001, c.z);
    m.receiveShadow = true;
    m.name = 'shadow-catcher';
    group.add(m);
  };
  const ours = scene.userData.__hbEnv !== false; // false = the scene set its own environment
  if (ours) scene.environment = null;
  scene.environmentIntensity = 1;
  if (preset === 'studio') {
    group.add(new THREE.HemisphereLight(0xffffff, 0x3a3f4a, 0.55));
    dir(0xffffff, 1.5, at(0.9, 1.4, 1.1), true);
    catcher(0.18);
    dir(0xdfe8ff, 0.45, at(-1.3, 0.6, 0.8));
    dir(0xffffff, 0.9, at(-0.2, 1.0, -1.5));
    if (ours) { scene.environment = studioEnv; scene.environmentIntensity = 0.45; }
  } else if (preset === 'daylight') {
    group.add(new THREE.HemisphereLight(0xcfe3ff, 0x7a6a55, 1.1));
    dir(0xfff1dc, 2.6, at(0.9, 1.7, 1.2), true);
    catcher(0.28);
    if (ours) { scene.environment = studioEnv; scene.environmentIntensity = 0.15; }
  } else if (preset === 'rim') {
    group.add(new THREE.HemisphereLight(0x3a4560, 0x141210, 0.9));
    dir(0xff8a3d, 3.4, at(-1.2, 0.7, -1.2));
    dir(0xffb066, 2.6, at(1.3, 0.9, -1.0));
    dir(0xaab8ff, 0.9, at(0.5, 0.6, 1.6));
  }
  applyMode(scene);
}

function applyMode(scene = userScene) {
  const wire = mode === 'wireframe';
  scene.overrideMaterial = preset === 'wire' ? overrideWire : mode === 'normal' ? overrideNormal : null;
  scene.traverse((o) => {
    if (!o.material || isOurs(o)) return;
    for (const m of [].concat(o.material)) {
      if (m.userData.__hbWire0 === undefined) m.userData.__hbWire0 = !!m.wireframe;
      if ('wireframe' in m) m.wireframe = wire || m.userData.__hbWire0;
    }
  });
  syncButtons();
}

function isOurs(o) {
  for (let x = o; x; x = x.parent) if (x.name === LIGHTS) return true;
  return false;
}

// ---------------------------------------------------------------------------------------------------------------
// object keys, signatures, stats
// ---------------------------------------------------------------------------------------------------------------
function segName(o) {
  const p = o.parent;
  if (!p) return o.name || o.type;
  if (o.name) {
    const same = p.children.filter((s) => s.name === o.name);
    return same.length > 1 ? `${o.name}#${same.indexOf(o) + 1}` : o.name;
  }
  const same = p.children.filter((s) => !s.name && s.type === o.type);
  return `${o.type}[${same.indexOf(o) + 1}]`;
}
function keyOf(o, root = userScene) {
  const segs = [];
  for (let x = o; x && x !== root; x = x.parent) segs.unshift(segName(x));
  return segs.join('/');
}
function userObjects(root) {
  const out = [];
  const targets = new Set();
  root.traverse((o) => { if (o.isLight && o.target && !o.target.name) targets.add(o.target); });
  root.traverse((o) => { if (o !== root && !isOurs(o) && !targets.has(o)) out.push(o); });
  return out;
}
const rnd = (n) => Math.round(n * 1000) / 1000;
function signature(o) {
  const s = { t: o.type, p: o.position.toArray().map(rnd), r: [o.rotation.x, o.rotation.y, o.rotation.z].map(rnd), s: o.scale.toArray().map(rnd), v: o.visible };
  const g = o.geometry;
  if (g) {
    s.g = g.type;
    if (g.parameters) s.gp = JSON.stringify(g.parameters, (k, v) => (typeof v === 'number' ? rnd(v) : v));
    else {
      s.gc = g.attributes.position ? g.attributes.position.count : 0;
      if (!g.boundingBox) g.computeBoundingBox();
      s.gb = [...g.boundingBox.min.toArray(), ...g.boundingBox.max.toArray()].map(rnd);
    }
  }
  if (o.material) {
    s.m = [].concat(o.material).map((m) => [m.type, m.color && m.color.getHexString(), m.emissive && m.emissive.getHexString(),
      m.roughness != null ? rnd(m.roughness) : '', m.metalness != null ? rnd(m.metalness) : '', rnd(m.opacity), m.map ? 1 : 0].join(',')).join('|');
  }
  if (o.isLight) s.l = [o.color.getHexString(), rnd(o.intensity), o.distance != null ? rnd(o.distance) : ''].join(',');
  return JSON.stringify(s);
}
function signatures(root) {
  root.updateMatrixWorld(true);
  const m = new Map();
  for (const o of userObjects(root)) m.set(keyOf(o, root), signature(o));
  return m;
}
function stats(root) {
  let meshes = 0, triangles = 0, lights = 0, objects = 0;
  const mats = new Set();
  for (const o of userObjects(root)) {
    objects++;
    if (o.isLight) lights++;
    if (!o.isMesh) continue;
    meshes++;
    const g = o.geometry;
    const n = g.index ? g.index.count / 3 : (g.attributes.position ? g.attributes.position.count / 3 : 0);
    triangles += Math.round(n * (o.isInstancedMesh ? o.count : 1));
    for (const m of [].concat(o.material)) mats.add(m.uuid);
  }
  return { meshes, triangles, materials: mats.size, lights, objects };
}
function computeBounds(root) {
  const box = new THREE.Box3();
  root.updateMatrixWorld(true);
  for (const o of userObjects(root)) if (o.isMesh || o.isLine || o.isPoints) box.expandByObject(o, true);
  if (box.isEmpty()) box.set(new THREE.Vector3(-1, 0, -1), new THREE.Vector3(1, 1, 1));
  const sphere = box.getBoundingSphere(new THREE.Sphere());
  return { center: sphere.center, radius: Math.max(sphere.radius, 1e-3), min: box.min.clone(), box };
}

// ---------------------------------------------------------------------------------------------------------------
// loading
// ---------------------------------------------------------------------------------------------------------------
function withStep(url, n) {
  const u = new URL(url, location.href);
  u.searchParams.set('hbstep', String(n == null ? Date.now() : n));
  return u.href;
}
function kindOf(name) {
  const n = (name || '').toLowerCase();
  if (n.endsWith('.scene.js') || n.endsWith('.scene.mjs')) return 'scene.js';
  if (n.endsWith('.scene.json')) return 'scene.json';
  const m = /\.([a-z0-9]+)$/.exec(n);
  return m ? m[1] : '';
}

let gltfLoader = null;
function getGltfLoader() {
  if (gltfLoader) return gltfLoader;
  gltfLoader = new GLTFLoader();
  const draco = new DRACOLoader();
  draco.setDecoderPath(new URL('../_vendor/three/examples/jsm/libs/draco/', location.href).href);
  gltfLoader.setDRACOLoader(draco);
  gltfLoader.setMeshoptDecoder(MeshoptDecoder);
  return gltfLoader;
}

function adopt(scene, root) {
  // move the loaded root's children into the user scene so locators read "Chair/Seat", not "Scene/Chair/Seat"
  if (root.isScene || (root.isGroup && !root.name)) {
    if (root.isScene) { if (root.background) scene.background = root.background; if (root.fog) scene.fog = root.fog; }
    for (const c of [...root.children]) scene.add(c);
  } else scene.add(root);
}

/** Build a fresh scene for `url` (kind decided from the file name). Returns {scene, handle, kind}. */
async function buildScene(url, name, stepN, { throwaway = false } = {}) {
  const kind = kindOf(name);
  const scene = new THREE.Scene();
  if (!throwaway) { const g = new THREE.Group(); g.name = LIGHTS; scene.add(g); }
  let h = null;
  const src = withStep(url, stepN);
  if (kind === 'scene.js') {
    const mod = await import(src);
    const build = mod.default || mod.build;
    if (typeof build !== 'function') throw new Error('模块没有 export default function build({THREE, scene, …})');
    const cam = throwaway ? camera.clone() : camera;
    const ctl = throwaway ? { target: new THREE.Vector3(), update() {}, addEventListener() {}, removeEventListener() {} } : controls;
    const envBefore = scene.environment;
    h = (await build({ THREE, scene, camera: cam, renderer, controls: ctl, step: stepN })) || null;
    scene.userData.__hbEnv = scene.environment && scene.environment !== envBefore ? false : true;
  } else if (kind === 'scene.json') {
    const json = await (await fetch(src, { cache: 'no-store' })).json();
    const obj = await new THREE.ObjectLoader().parseAsync(json);
    adopt(scene, obj);
  } else if (kind === 'glb' || kind === 'gltf') {
    const gltf = await getGltfLoader().loadAsync(src);
    adopt(scene, gltf.scene);
  } else if (kind === 'obj') {
    const text = await (await fetch(src, { cache: 'no-store' })).text();
    const group = new OBJLoader().parse(text);
    const hadNormals = /^vn\s/m.test(text);
    const base = new THREE.MeshStandardMaterial({ color: 0xc9ccd4, roughness: 0.45, metalness: 0.05, side: THREE.DoubleSide });
    group.traverse((o) => {
      if (!o.isMesh) return;
      if (!hadNormals) { const g = toCreasedNormals(o.geometry, Math.PI / 4.5); o.geometry.dispose(); o.geometry = g; }
      const old = [].concat(o.material);
      const hasColour = old.some((m) => m && m.name); // OBJ with a real mtl keeps its colours
      o.material = hasColour ? old.map((m) => new THREE.MeshStandardMaterial({ color: m.color, roughness: 0.5, side: THREE.DoubleSide, name: m.name })) : base;
      if (Array.isArray(o.material) && o.material.length === 1) o.material = o.material[0];
      old.forEach((m) => m && m.dispose());
    });
    adopt(scene, group);
  } else if (kind === 'stl') {
    const geo = await new STLLoader().loadAsync(src);
    if (!geo.attributes.normal) geo.computeVertexNormals();
    const mat = geo.hasColors ? new THREE.MeshStandardMaterial({ vertexColors: true, roughness: 0.5 }) : new THREE.MeshStandardMaterial({ color: 0xc9ccd4, roughness: 0.45, metalness: 0.05 });
    const mesh = new THREE.Mesh(geo, mat);
    mesh.name = (name || 'model').replace(/\.stl$/i, '');
    scene.add(mesh);
  } else {
    throw new Error(`不支持的 3D 文件类型：${name}`);
  }
  if (!throwaway) {
    scene.traverse((o) => { if (o.isMesh && kind !== 'scene.js') { o.castShadow = true; o.receiveShadow = true; } });
  }
  return { scene, handle: h, kind };
}

function disposeScene(scene, h) {
  if (!scene) return;
  try { if (h && typeof h.dispose === 'function') h.dispose(); } catch (e) { console.warn('[three-stage] scene dispose() failed', e); }
  scene.traverse((o) => {
    if (o.geometry) o.geometry.dispose();
    if (o.material) for (const m of [].concat(o.material)) {
      if (m === overrideNormal || m === overrideWire) continue;
      for (const k in m) { const v = m[k]; if (v && v.isTexture) v.dispose(); }
      m.dispose();
    }
    if (o.shadow && o.shadow.map) o.shadow.map.dispose();
  });
  if (scene.background && scene.background.isTexture) scene.background.dispose();
  if (scene.environment && scene.environment !== studioEnv) scene.environment.dispose();
}

async function prevSignatures(prev, name) {
  const k = prev.url + '#' + prev.step;
  if (prevCache.has(k)) return prevCache.get(k);
  const { scene, handle: h } = await buildScene(prev.url, name, prev.step, { throwaway: true });
  const sigs = signatures(scene);
  disposeScene(scene, h);
  prevCache.set(k, sigs);
  if (prevCache.size > 8) prevCache.delete(prevCache.keys().next().value);
  return sigs;
}

const pattern = (k) => k.replace(/[_\-#]?\d+([_\-]\d+)*$/, '*');
function computeDiff(prevSigs) {
  const added = [], changed = [], removed = [];
  if (!prevSigs) return { added, changed, removed, nav: [] };
  for (const [k, s] of curSigs) {
    if (!prevSigs.has(k)) added.push(k);
    else if (prevSigs.get(k) !== s) changed.push(k);
  }
  for (const k of prevSigs.keys()) if (!curSigs.has(k)) removed.push(k);
  const parentOf = (k) => k.slice(0, Math.max(0, k.lastIndexOf('/')));
  const addedSet = new Set(added), removedSet = new Set(removed);
  const addedRoots = added.filter((k) => !addedSet.has(parentOf(k)));
  const removedRoots = removed.filter((k) => !removedSet.has(parentOf(k)));
  // navigation stops: sibling runs like Bookshelf/Book_1_1..Book_3_9 collapse into one stop "Bookshelf/Book_*"
  const nav = [];
  const push = (k, kind) => {
    const g = pattern(k);
    const hit = nav.find((n) => n.kind === kind && n.group === g);
    if (hit) hit.keys.push(k); else nav.push({ key: k, group: g, kind, keys: [k] });
  };
  addedRoots.forEach((k) => push(k, 'added'));
  changed.forEach((k) => push(k, 'changed'));
  for (const n of nav) if (n.keys.length > 1) n.key = `${n.group} ×${n.keys.length}`;
  return { added: addedRoots, changed, removed: removedRoots, addedAll: added, nav };
}

// ---------------------------------------------------------------------------------------------------------------
// diff outlines (fat lines in the helper scene, following the meshes' world matrices)
// ---------------------------------------------------------------------------------------------------------------
const outlineTargets = []; // {line, obj, kind}
function cssColor(name, fallback) {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  try { return new THREE.Color(v || fallback); } catch { return new THREE.Color(fallback); }
}
function clearOutlines() {
  for (const t of outlineTargets) { t.line.geometry.dispose(); t.line.material.dispose(); outlines.remove(t.line); }
  outlineTargets.length = 0;
}
function outlineMesh(obj, color, kind) {
  let line;
  if (obj.isMesh) {
    const eg = new THREE.EdgesGeometry(obj.geometry, 28);
    const g = new LineSegmentsGeometry().fromEdgesGeometry(eg);
    eg.dispose();
    line = new LineSegments2(g, new LineMaterial({ color, linewidth: 2, transparent: true, depthTest: false }));
  } else {
    // lights & other non-mesh objects: a small octahedron marker
    const r = bounds.radius * 0.04;
    const eg = new THREE.EdgesGeometry(new THREE.OctahedronGeometry(r));
    const g = new LineSegmentsGeometry().fromEdgesGeometry(eg);
    eg.dispose();
    line = new LineSegments2(g, new LineMaterial({ color, linewidth: 2, transparent: true, depthTest: false }));
    line.userData.marker = true;
  }
  line.matrixAutoUpdate = false;
  line.renderOrder = 10;
  line.frustumCulled = false;
  outlines.add(line);
  outlineTargets.push({ line, obj, kind });
}
function buildOutlines() {
  clearOutlines();
  const green = cssColor('--hb-added', '#2fbf71'), yellow = cssColor('--hb-changed', '#f2b93b');
  const byKey = new Map(userObjects(userScene).map((o) => [keyOf(o), o]));
  const addedAll = new Set(diff.addedAll || []);
  for (const [key, o] of byKey) {
    if (addedAll.has(key) && (o.isMesh || o.isLight)) outlineMesh(o, green, 'added');
  }
  for (const key of diff.changed) {
    const o = byKey.get(key);
    if (!o) continue;
    if (o.isMesh || o.isLight) outlineMesh(o, yellow, 'changed');
    else o.traverse((c) => { if (c.isMesh && !addedAll.has(keyOf(c))) outlineMesh(c, yellow, 'changed'); });
  }
  hlStart = performance.now();
  outlines.visible = highlight;
}
function updateOutlines(now) {
  const t = (now - hlStart) / 1000;
  const pulsing = t < 3.5;
  const k = pulsing ? 0.5 + 0.5 * Math.sin(t * 7) : 0;
  for (const o of outlineTargets) {
    if (o.line.userData.marker) {
      const p = new THREE.Vector3().setFromMatrixPosition(o.obj.matrixWorld);
      o.line.matrix.makeTranslation(p.x, p.y, p.z);
    } else o.line.matrix.copy(o.obj.matrixWorld);
    o.line.matrixWorld.copy(o.line.matrix);
    const m = o.line.material;
    m.linewidth = pulsing ? 2 + 2.5 * k : (o.kind === 'focus' ? 3 : 1.6);
    m.opacity = pulsing ? 0.55 + 0.45 * k : 0.9;
    m.depthTest = !pulsing && o.kind !== 'focus';
  }
}

// ---------------------------------------------------------------------------------------------------------------
// camera helpers
// ---------------------------------------------------------------------------------------------------------------
function fitCamera(b = bounds, animate = false) {
  const dirv = new THREE.Vector3(1, 0.72, 1.25).normalize();
  const fov = THREE.MathUtils.degToRad(camera.fov);
  const dist = (b.radius / Math.sin(fov / 2)) * 1.02;
  const pos = b.center.clone().add(dirv.multiplyScalar(dist));
  flyTo(pos, b.center.clone(), animate ? 600 : 0);
  camera.near = Math.max(b.radius / 500, 0.001);
  camera.far = Math.max(b.radius * 200, 50);
  camera.updateProjectionMatrix();
}
function flyTo(pos, target, ms = 600) {
  if (!ms) { camera.position.copy(pos); controls.target.copy(target); controls.update(); flight = null; return; }
  flight = { p0: camera.position.clone(), t0: controls.target.clone(), p1: pos, t1: target, start: performance.now(), ms };
}
function frameObject(objs) {
  const box = new THREE.Box3();
  for (const o of [].concat(objs)) {
    const b = new THREE.Box3().setFromObject(o, true);
    if (b.isEmpty()) b.setFromCenterAndSize(new THREE.Vector3().setFromMatrixPosition(o.matrixWorld), new THREE.Vector3(1, 1, 1).multiplyScalar(bounds.radius * 0.2));
    box.union(b);
  }
  const s = box.getBoundingSphere(new THREE.Sphere());
  const r = Math.max(s.radius, bounds.radius * 0.18);
  const dirv = camera.position.clone().sub(controls.target).normalize();
  const dist = (r / Math.sin(THREE.MathUtils.degToRad(camera.fov) / 2)) * 1.6;
  flyTo(s.center.clone().add(dirv.multiplyScalar(dist)), s.center.clone());
}
function cameraState() {
  return { position: camera.position.toArray().map(rnd), target: controls.target.toArray().map(rnd) };
}
function saveState() {
  HBLens.setState({ camera: cameraState(), preset, mode, highlight });
}
controls.addEventListener('end', saveState);

// ---------------------------------------------------------------------------------------------------------------
// render loop
// ---------------------------------------------------------------------------------------------------------------
const timer = new THREE.Timer();
let frameWaiters = [];
function resize() {
  const w = Math.max(1, view.clientWidth), h = Math.max(1, view.clientHeight);
  renderer.setSize(w, h, false);
  camera.aspect = w / h;
  camera.updateProjectionMatrix();
}
new ResizeObserver(resize).observe(view);
resize();

function frame(now) {
  requestAnimationFrame(frame);
  renderOnce(now);
}
function renderOnce(now = performance.now()) {
  timer.update(now);
  const dt = Math.min(timer.getDelta(), 0.1);
  if (flight) {
    const t = Math.min(1, (now - flight.start) / flight.ms);
    const e = t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
    camera.position.lerpVectors(flight.p0, flight.p1, e);
    controls.target.lerpVectors(flight.t0, flight.t1, e);
    if (t >= 1) { flight = null; saveState(); }
  }
  controls.update();
  if (handle && typeof handle.update === 'function' && !updateBroken) {
    try { handle.update(dt); } catch (e) { updateBroken = true; showError('场景 update() 出错，已停止动画', e); }
  }
  grid.update();
  userScene.updateMatrixWorld();
  updateOutlines(now);
  renderer.autoClear = true;
  renderer.render(userScene, camera);
  renderer.autoClear = false;
  renderer.render(helper, camera);
  gizmo.render();
  renderer.autoClear = true;
  placePins();
  const ws = frameWaiters;
  frameWaiters = [];
  ws.forEach((f) => f());
}
requestAnimationFrame(frame);
function nextFrames(n = 2) {
  return new Promise((ok) => {
    let left = n;
    const tick = () => { if (--left <= 0) ok(); else frameWaiters.push(tick); };
    frameWaiters.push(tick);
    setTimeout(() => { renderOnce(); ok(); }, 600); // safety net if rAF is throttled
  });
}

// ---------------------------------------------------------------------------------------------------------------
// pins
// ---------------------------------------------------------------------------------------------------------------
const pinLayer = $('ts-pins');
let pins = [];
function drawPins() {
  pinLayer.innerHTML = '';
  pins = HBLens.annotations.map((a, i) => {
    const el = document.createElement('div');
    el.className = 'hb-pin';
    el.dataset.state = a.state || 'open';
    el.title = `${a.locator}${a.note ? ' — ' + a.note : ''}`;
    el.innerHTML = `<span>${i + 1}</span>`;
    el.addEventListener('click', (e) => { e.stopPropagation(); focusOn(a); });
    pinLayer.appendChild(el);
    const p = a.anchor && Array.isArray(a.anchor.point) ? new THREE.Vector3(...a.anchor.point) : null;
    return { el, p, a };
  });
  placePins();
}
const _v = new THREE.Vector3();
function placePins() {
  if (!pins.length) return;
  const w = view.clientWidth, h = view.clientHeight;
  for (const pin of pins) {
    let x, y, vis = true;
    if (pin.p) {
      _v.copy(pin.p).project(camera);
      vis = _v.z < 1 && _v.z > -1;
      x = (_v.x * 0.5 + 0.5) * w;
      y = (-_v.y * 0.5 + 0.5) * h;
    } else if (pin.a.anchor && pin.a.anchor.x != null) {
      x = pin.a.anchor.x * w; y = pin.a.anchor.y * h;
    } else vis = false;
    pin.el.style.display = vis ? '' : 'none';
    if (vis) { pin.el.style.left = x + 'px'; pin.el.style.top = y + 'px'; }
  }
}
function focusOn(a) {
  if (!a) return;
  const anc = a.anchor || {};
  const key = anc.object || (a.locator || '').replace(/^obj:/, '');
  const obj = key ? findByKey(key) : null;
  if (anc.camera && anc.camera.position && anc.camera.target) {
    flyTo(new THREE.Vector3(...anc.camera.position), new THREE.Vector3(...anc.camera.target));
  } else if (obj) frameObject(obj);
  if (obj) flashObject(obj);
  const idx = HBLens.annotations.findIndex((x) => x.locator === a.locator && (!a.id || x.id === a.id));
  const pin = pins[idx >= 0 ? idx : pins.findIndex((p) => p.a.locator === a.locator)];
  if (pin) { pin.el.classList.remove('hb-flash'); void pin.el.offsetWidth; pin.el.classList.add('hb-flash'); }
}
function findByKey(key) {
  let found = null;
  for (const o of userObjects(userScene)) if (keyOf(o) === key) { found = o; break; }
  return found;
}
function flashObject(objs) {
  const accent = cssColor('--hb-accent', '#6ea8fe');
  const before = outlineTargets.length;
  for (const o of [].concat(objs)) {
    if (o.isMesh || o.isLight) outlineMesh(o, accent, 'focus');
    o.traverse((c) => { if (c !== o && c.isMesh) outlineMesh(c, accent, 'focus'); });
  }
  const mine = outlineTargets.slice(before);
  outlines.visible = true;
  setTimeout(() => {
    for (const t of mine) {
      const i = outlineTargets.indexOf(t);
      if (i >= 0) { outlineTargets.splice(i, 1); outlines.remove(t.line); t.line.geometry.dispose(); t.line.material.dispose(); }
    }
    outlines.visible = highlight;
  }, 1600);
}

// ---------------------------------------------------------------------------------------------------------------
// picking
// ---------------------------------------------------------------------------------------------------------------
const ray = new THREE.Raycaster();
let down = null;
canvas.addEventListener('pointerdown', (e) => { if (e.button === 0) down = { x: e.clientX, y: e.clientY }; });
canvas.addEventListener('pointerup', (e) => {
  if (!down || e.button !== 0) return;
  const moved = Math.hypot(e.clientX - down.x, e.clientY - down.y);
  down = null;
  if (moved > 4) return;
  pick(e.clientX, e.clientY);
});
function pick(cx, cy) {
  const r = canvas.getBoundingClientRect();
  const nx = (cx - r.left) / r.width, ny = (cy - r.top) / r.height;
  ray.setFromCamera(new THREE.Vector2(nx * 2 - 1, -(ny * 2 - 1)), camera);
  const roots = userScene.children.filter((c) => c.name !== LIGHTS);
  const hit = ray.intersectObjects(roots, true).find((h) => h.object.isMesh && h.object.visible && !isOurs(h.object));
  const cam = cameraState();
  if (!hit) {
    const xy = `${nx.toFixed(2)},${ny.toFixed(2)}`;
    HBLens.point({ locator: 'xy:' + xy, anchor: { x: rnd(nx), y: rnd(ny), object: null, point: null, normal: null, camera: cam }, excerpt: '（空白处）' });
    $('ts-hint').textContent = `xy:${xy} · 未命中物体`;
    return;
  }
  const o = hit.object;
  const key = keyOf(o);
  const n = hit.face ? hit.face.normal.clone().transformDirection(o.matrixWorld) : new THREE.Vector3(0, 1, 0);
  const m = [].concat(o.material)[hit.face && Array.isArray(o.material) ? hit.face.materialIndex : 0] || {};
  const matTxt = `${m.name || m.type || ''}${m.color ? ' #' + m.color.getHexString() : ''}`;
  const anchor = { object: key, point: hit.point.toArray().map(rnd), normal: n.toArray().map(rnd), camera: cam, x: rnd(nx), y: rnd(ny) };
  const annotated = HBLens.point({ locator: 'obj:' + key, anchor, excerpt: `${o.name || o.type} · ${matTxt}` });
  $('ts-hint').textContent = `obj:${key} · ${matTxt} · (${anchor.point.map((v) => v.toFixed(2)).join(', ')})`;
  if (!annotated) flashObject(o);
}

// ---------------------------------------------------------------------------------------------------------------
// toolbar
// ---------------------------------------------------------------------------------------------------------------
function syncButtons() {
  for (const b of document.querySelectorAll('#ts-preset .lt-btn')) b.classList.toggle('on', b.dataset.v === preset);
  for (const b of document.querySelectorAll('#ts-mode .lt-btn')) { b.classList.toggle('on', b.dataset.v === mode); b.disabled = preset === 'wire'; }
  $('ts-hl').classList.toggle('on', highlight);
}
$('ts-preset').addEventListener('click', (e) => {
  const v = e.target.closest('.lt-btn')?.dataset.v;
  if (!v) return;
  preset = v;
  applyPreset();
  saveState();
});
$('ts-mode').addEventListener('click', (e) => {
  const v = e.target.closest('.lt-btn')?.dataset.v;
  if (!v) return;
  mode = v;
  applyMode();
  saveState();
});
$('ts-hl').addEventListener('click', () => { highlight = !highlight; outlines.visible = highlight; if (highlight) hlStart = performance.now(); syncButtons(); saveState(); });
$('ts-fit').addEventListener('click', () => fitCamera(bounds, true));
function nav(d) {
  if (!diff.nav.length) return;
  navIdx = (navIdx + d + diff.nav.length) % diff.nav.length;
  const it = diff.nav[navIdx];
  const objs = it.keys.map(findByKey).filter(Boolean);
  if (objs.length) { frameObject(objs); flashObject(objs); }
  $('ts-hint').textContent = `${navIdx + 1}/${diff.nav.length} · ${it.kind === 'added' ? '新增' : '修改'} · obj:${it.key}`;
}
$('ts-prev').addEventListener('click', () => nav(-1));
$('ts-next').addEventListener('click', () => nav(1));
window.addEventListener('keydown', (e) => {
  if (e.target.closest && e.target.closest('input,textarea')) return;
  if (e.key === 'f' || e.key === 'F') fitCamera(bounds, true);
  else if (e.key === 'n') nav(1);
  else if (e.key === 'p') nav(-1);
});

function summarise(d) {
  // "Bookshelf/Book_1_1 … Book_3_9" -> "Bookshelf/Book_* ×27"
  const groups = new Map();
  for (const k of d.added) { const g = pattern(k); groups.set(g, (groups.get(g) || 0) + 1); }
  const parts = [...groups].map(([g, n]) => (n > 1 ? `${g} ×${n}` : d.added.find((k) => pattern(k) === g)));
  let s = d.added.length ? '本步新增：' + parts.slice(0, 6).join('、') + (parts.length > 6 ? ` 等 ${parts.length} 组` : '') : '';
  if (d.changed.length) s += (s ? '；' : '') + `修改 ${d.changed.length} 个对象`;
  if (d.removed.length) s += (s ? '；' : '') + `删除：${d.removed.slice(0, 4).join('、')}${d.removed.length > 4 ? '…' : ''}`;
  return s;
}
function showError(title, err) {
  const box = $('ts-err');
  const msg = String((err && err.message) || err);
  const where = err && err.stack ? String(err.stack).split('\n').find((l) => /\.(m?js|json)/.test(l) && /hbstep|scene/.test(l)) || '' : '';
  box.innerHTML = `<b>${title}</b>\n`;
  box.appendChild(document.createTextNode(msg + (where ? '\n' + where.trim() : '')));
  box.hidden = false;
}
const fmt = (n) => (n >= 1e6 ? (n / 1e6).toFixed(1) + 'M' : n >= 1e4 ? (n / 1e3).toFixed(1) + 'k' : String(n));

// ---------------------------------------------------------------------------------------------------------------
// protocol
// ---------------------------------------------------------------------------------------------------------------
HBLens.onLoad(async (msg) => {
  const token = ++loadToken;
  const t = msg.target || {};
  const name = t.name || (t.path || t.url || '').split(/[\\/]/).pop();
  const stepN = msg.step ? msg.step.n : null;
  $('ts-title').textContent = name || '3D 场景';
  $('ts-title').title = t.path || t.url || '';
  $('ts-step').textContent = stepN != null ? `第 ${stepN} 步` : '';
  const sameTarget = lastName === name;
  const st = msg.state || null;
  if (!sameTarget && st) {
    if (st.preset) preset = st.preset;
    if (st.mode) mode = st.mode;
    if (typeof st.highlight === 'boolean') highlight = st.highlight;
  }
  // build the new scene first; the previous one stays on screen until this succeeds
  let built;
  try {
    built = await buildScene(t.url, name, stepN);
  } catch (e) {
    if (token !== loadToken) return null;
    showError(`无法加载 ${name}`, e);
    $('ts-msg').hidden = lastName !== null;
    if (lastName === null) $('ts-msg').textContent = '';
    throw e;
  }
  if (token !== loadToken) { disposeScene(built.scene, built.handle); return null; }
  $('ts-err').hidden = true;
  $('ts-msg').hidden = true;
  const old = userScene, oldHandle = handle;
  userScene = built.scene;
  handle = built.handle;
  updateBroken = false;
  bounds = computeBounds(userScene);
  grid.setCell(Math.pow(10, Math.round(Math.log10(Math.max(bounds.radius, 1e-3))) - 1));
  const muted = cssColor('--hb-muted', '#8b93a3');
  grid.setColor(muted, document.documentElement.getAttribute('data-theme') === 'light' ? 0.75 : 0.55);
  overrideWire.color.copy(cssColor('--hb-text', '#e6e8ee'));
  applyPreset();
  disposeScene(old, oldHandle);

  if (!sameTarget) {
    if (st && st.camera && st.camera.position) flyTo(new THREE.Vector3(...st.camera.position), new THREE.Vector3(...st.camera.target), 0);
    else fitCamera(bounds);
  }
  camera.far = Math.max(camera.far, bounds.radius * 200);
  camera.near = Math.min(camera.near, Math.max(bounds.radius / 500, 0.001));
  camera.updateProjectionMatrix();
  lastName = name;

  // diff against the previous version
  curSigs = signatures(userScene);
  let diffError = null;
  let prevSigs = null;
  if (msg.prev && msg.prev.url) {
    try { prevSigs = await prevSignatures(msg.prev, name); } catch (e) { diffError = String((e && e.message) || e); }
  }
  if (token !== loadToken) return null;
  diff = computeDiff(prevSigs);
  navIdx = -1;
  buildOutlines();
  const s = stats(userScene);
  $('ts-stats').innerHTML = `<b>${fmt(s.meshes)}</b> 网格 · <b>${fmt(s.triangles)}</b> 三角面 · <b>${fmt(s.materials)}</b> 材质${s.lights ? ` · <b>${s.lights}</b> 灯光` : ''}`;
  const chg = $('ts-chg');
  if (prevSigs) chg.innerHTML = `<span class="a">＋${diff.added.length}</span><span class="c">～${diff.changed.length}</span><span class="r">－${diff.removed.length}</span>`;
  else chg.innerHTML = msg.prev ? '<span class="lt-muted">无法对比</span>' : '';
  chg.title = prevSigs ? `相对第 ${msg.prev.step} 步：新增 ${diff.added.length}，修改 ${diff.changed.length}，删除 ${diff.removed.length}` +
    (diff.removed.length ? `\n已删除：${diff.removed.slice(0, 12).join('、')}` : '') : (diffError || '');
  $('ts-prev').disabled = $('ts-next').disabled = !diff.nav.length;
  $('ts-hl').disabled = !prevSigs;
  $('ts-hint').textContent = prevSigs && diff.nav.length ? summarise(diff) : '';
  syncButtons();
  drawPins();
  await nextFrames(2);
  saveState();
  return {
    kind: built.kind, step: stepN, ...s,
    bounds: { center: bounds.center.toArray().map(rnd), radius: rnd(bounds.radius) },
    changes: { added: diff.added.length, changed: diff.changed.length, removed: diff.removed.length },
    addedObjects: diff.added, changedObjects: diff.changed, removedObjects: diff.removed,
    ...(diffError ? { diffError } : {}),
  };
});
HBLens.onAnnotations(() => drawPins());
HBLens.onFocus((m) => {
  const a = HBLens.annotations.find((x) => x.locator === m.locator) || { locator: m.locator, anchor: m.anchor };
  focusOn({ ...a, anchor: m.anchor || a.anchor });
});
HBLens.onMode(() => {});
syncButtons();
