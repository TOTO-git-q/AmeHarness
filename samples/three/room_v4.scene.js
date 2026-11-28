// room.scene.js — Stage Lens "three-stage" scene module (version 4 of 4).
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

  // --- v2: furniture ------------------------------------------------------------------------
  const sofa = group('Sofa', -0.9, 0, 0.9);
  box('Sofa_Base', 2.2, 0.42, 0.9, 0x6b8fa8, 0, 0.21, 0, sofa);
  box('Sofa_Back', 2.2, 0.55, 0.2, 0x6b8fa8, 0, 0.62, -0.35, sofa);
  box('Sofa_Arm_L', 0.2, 0.3, 0.9, 0x6b8fa8, -1.0, 0.55, 0, sofa);
  box('Sofa_Arm_R', 0.2, 0.3, 0.9, 0x6b8fa8, 1.0, 0.55, 0, sofa);
  for (let i = 0; i < 2; i++) box('Cushion_' + (i + 1), 0.95, 0.12, 0.7, 0xe9dcc5, -0.5 + i, 0.48, 0.05, sofa);
  const table = group('CoffeeTable', -0.9, 0, -0.45);
  box('Table_Top', 1.1, 0.05, 0.6, 0xa87b51, 0, 0.42, 0, table);
  for (const [i, [x, z]] of [[-0.5, -0.25], [0.5, -0.25], [-0.5, 0.25], [0.5, 0.25]].entries())
    box('Table_Leg_' + (i + 1), 0.05, 0.4, 0.05, 0xa87b51, x, 0.2, z, table);
  const shelf = group('Bookshelf', 2.0, 0, -2.25);
  box('Shelf_Frame_L', 0.04, 2.0, 0.35, 0xa87b51, -0.5, 1.0, 0, shelf);
  box('Shelf_Frame_R', 0.04, 2.0, 0.35, 0xa87b51, 0.5, 1.0, 0, shelf);
  for (let i = 0; i < 5; i++) box('Shelf_Board_' + (i + 1), 1.0, 0.04, 0.35, 0xa87b51, 0, 0.02 + i * 0.49, 0, shelf);

  // --- v3: lighting and materials ------------------------------------------------------------
  scene.background = new THREE.Color(0x20242c);
  const lamp = group('FloorLamp', -2.5, 0, -2.0);
  box('Lamp_Base', 0.3, 0.04, 0.3, 0x2b2b2b, 0, 0.02, 0, lamp, { metalness: 0.8, roughness: 0.3 });
  const pole = new THREE.Mesh(new THREE.CylinderGeometry(0.02, 0.02, 1.6, 12), new THREE.MeshStandardMaterial({ color: 0x2b2b2b, metalness: 0.8, roughness: 0.3 }));
  pole.name = 'Lamp_Pole'; pole.position.y = 0.82; lamp.add(pole);
  const shade = new THREE.Mesh(new THREE.ConeGeometry(0.26, 0.32, 24, 1, true), new THREE.MeshStandardMaterial({ color: 0xffe2b0, emissive: 0xffb347, emissiveIntensity: 0.6, side: THREE.DoubleSide }));
  shade.name = 'Lamp_Shade'; shade.position.y = 1.72; lamp.add(shade);
  const bulb = new THREE.PointLight(0xffc27a, 6, 6, 1.6);
  bulb.name = 'Lamp_Light'; bulb.position.y = 1.65; bulb.castShadow = true; lamp.add(bulb);
  const sun = new THREE.DirectionalLight(0xdfe9ff, 1.2);
  sun.name = 'Window_Sun'; sun.position.set(-1.5, 3.5, -5); sun.target.position.set(0, 0, 0.5);
  sun.castShadow = true; scene.add(sun, sun.target);
  // glossier wood and a fabric sheen on the sofa
  scene.traverse((o) => {
    if (o.isMesh && /^(Table_|Shelf_)/.test(o.name)) { o.material.color.set(0x8a5a35); o.material.roughness = 0.45; }
    if (o.isMesh && /^Sofa_/.test(o.name)) { o.material.color.set(0x3f6f8f); o.material.roughness = 0.95; }
  });

  // --- v4: details ---------------------------------------------------------------------------
  const rug = new THREE.Mesh(new THREE.CylinderGeometry(1.3, 1.3, 0.015, 48), new THREE.MeshStandardMaterial({ color: 0xc9b38a, roughness: 1 }));
  rug.name = 'Rug'; rug.position.set(-0.9, 0.008, 0.1); rug.scale.z = 0.7; rug.receiveShadow = true; scene.add(rug);
  const plant = group('Plant', 2.3, 0, 1.6);
  const pot = new THREE.Mesh(new THREE.CylinderGeometry(0.22, 0.16, 0.4, 20), new THREE.MeshStandardMaterial({ color: 0xb5651d, roughness: 0.7 }));
  pot.name = 'Plant_Pot'; pot.position.y = 0.2; plant.add(pot);
  for (let i = 0; i < 7; i++) {
    const leaf = new THREE.Mesh(new THREE.SphereGeometry(0.17 + (i % 3) * 0.03, 16, 12), new THREE.MeshStandardMaterial({ color: 0x2f7d32, roughness: 0.6 }));
    leaf.name = 'Plant_Leaf_' + (i + 1);
    const a = i * 0.9;
    leaf.position.set(Math.cos(a) * 0.16, 0.55 + (i % 4) * 0.12, Math.sin(a) * 0.16);
    plant.add(leaf);
  }
  const books = scene.getObjectByName('Bookshelf');
  const palette = [0xb03a2e, 0x1f618d, 0xd4ac0d, 0x117a65, 0x6c3483, 0xca6f1e];
  for (let s = 1; s < 4; s++) for (let i = 0; i < 9; i++) {
    const h = 0.26 + ((i * 7 + s * 3) % 5) * 0.03;
    box('Book_' + s + '_' + (i + 1), 0.08, h, 0.24, palette[(i + s) % palette.length], -0.4 + i * 0.1, 0.04 + s * 0.49 + h / 2, 0, books, { roughness: 0.6 });
  }
  const frame = group('Picture', -0.9, 1.75, -2.43);
  box('Picture_Frame', 1.2, 0.8, 0.04, 0x222222, 0, 0, 0, frame);
  box('Picture_Canvas', 1.08, 0.68, 0.02, 0x6fa8dc, 0, 0, 0.02, frame, { emissive: 0x0b2a4a, emissiveIntensity: 0.3 });
  const fan = group('CeilingFan', -0.6, 2.55, 0.2);
  for (let i = 0; i < 4; i++) {
    const blade = box('Fan_Blade_' + (i + 1), 0.7, 0.02, 0.14, 0xe8e2d6, 0, 0, 0, fan);
    blade.rotation.y = (i * Math.PI) / 2; blade.position.set(Math.cos((i * Math.PI) / 2) * 0.4, 0, -Math.sin((i * Math.PI) / 2) * 0.4);
  }
  updates.push((dt) => { fan.rotation.y += dt * 1.6; });

  if (step === undefined) console.log('room.scene.js built without a step number');
  return {
    update(dt) { for (const u of updates) u(dt); },
    dispose() { updates.length = 0; },
  };
}
