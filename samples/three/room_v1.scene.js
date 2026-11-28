// room.scene.js — Stage Lens "three-stage" scene module (version 1 of 4).
// Contract: export default function build({THREE, scene, camera, renderer, controls, step}) -> {update?(dt), dispose?()}
export default function build({ THREE, scene, camera, step }) {
  const box = (name, w, h, d, color, x, y, z, parent = scene, opts = {}) => {
    const m = new THREE.Mesh(new THREE.BoxGeometry(w, h, d), new THREE.MeshStandardMaterial({ color, roughness: 0.8, ...opts }));
    m.name = name;
    m.position.set(x, y, z);
    m.castShadow = m.receiveShadow = true;
    parent.add(m);
    return m;
  };
  const group = (name, x = 0, y = 0, z = 0, parent = scene) => {
    const g = new THREE.Group();
    g.name = name;
    g.position.set(x, y, z);
    parent.add(g);
    return g;
  };
  const updates = [];

  // --- v1: the empty room -------------------------------------------------------------------
  const room = group('Room');
  box('Floor', 6, 0.1, 5, 0xd8cbb3, 0, -0.05, 0, room);
  box('Wall_Back', 6, 2.8, 0.1, 0xece7df, 0, 1.4, -2.5, room);
  box('Wall_Left', 0.1, 2.8, 5, 0xece7df, -3, 1.4, 0, room);
  const win = box('Window', 1.6, 1.1, 0.04, 0xbfd9f2, -0.6, 1.6, -2.44, room, { roughness: 0.1, metalness: 0.1 });
  box('Window_Sill', 1.8, 0.06, 0.18, 0xf0f0f0, -0.6, 1.02, -2.4, room);

  if (step === undefined) console.log('room.scene.js built without a step number');
  return {
    update(dt) { for (const u of updates) u(dt); },
    dispose() { updates.length = 0; },
  };
}
