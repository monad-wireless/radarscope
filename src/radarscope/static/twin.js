// radarscope: the room in the Live view. The room plan (named walls, floors, furniture) as a lit 3D model
// and as a floor plan, with the radar's data on both, the tools to correct the plan, and the activity list.
//
// Frames. The room plan has its own frame (metres, Z up). The radar's data is in the radar's frame
// (x sideways, y along the boresight, z up from the radar). The pose joins them. In 3D, everything the
// radar measured hangs on one group that sits at the pose, so a pose change moves one matrix.
//
// Cost. A radar frame updates one point buffer and a few pooled objects. The plan's fixed layers are
// drawn once into their own canvas and copied per frame. The 3D picture is drawn at most 30 times per
// second, and not at all when nothing changed and the camera is at rest.
import * as THREE from "three";
import {OrbitControls} from "./vendor/OrbitControls.js";
import * as scan from "./scene3d.js";

const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
const css = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const dark = () => matchMedia("(prefers-color-scheme: dark)").matches;
const TRACK_COLORS = ["#D55E00", "#0072B2", "#009E73", "#CC79A7", "#E69F00", "#56B4E9"];
const trackColor = id => TRACK_COLORS[(id - 1) % TRACK_COLORS.length];
const C = {moving: "#D55E00", still: "#009E73", presence: "#0072B2", static: "#7b8798", radar: "#E69F00", path: "#7b61a8",
           surface: "#009E73", edge: "#E69F00", none: "#c8102e"};
const RAMP = [[84, 15, 109], [158, 42, 99], [220, 80, 60], [249, 150, 30], [252, 225, 120]];
function ramp(t) {
  t = Math.max(0, Math.min(1, t)) * (RAMP.length - 1);
  const i = Math.min(RAMP.length - 2, Math.floor(t)), f = t - i, a = RAMP[i], b = RAMP[i + 1];
  return [a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f, a[2] + (b[2] - a[2]) * f];
}
const FOV_AZ = 60 * Math.PI / 180, FOV_EL = 40 * Math.PI / 180;
const CLASSES = ["sofa", "chair", "table", "bed", "cabinet", "television", "appliance", "furniture"];

let deps = null;
const S = {
  on: false, hello: null, last: null, trail: [], room: null, fusion: null, built: null, three: null, timer: null, raf: 0, dirty: true,
  layers: {points: true, tracks: true, paths: true, walked: false, dwell: true, image: false, reflectors: false, labels: true, ceiling: false},
  edit: false, drag: null, hover: null, lit: new Set(), pulse: [], savedPose: null,
  events: [], paths: [], summary: null, summaryAt: 0, planView: null, fixed: null, fixedKey: "", sprites: new Map(),
};
const poseDirty = () => S.savedPose && JSON.stringify(S.savedPose) !== JSON.stringify(scan.pose());

// ---- geometry on the floor plane ---------------------------------------------------------------

function inTriangles(t, x, y) {  // t: rows of 6 numbers
  for (const q of t) {
    const d1 = (q[2] - q[0]) * (y - q[1]) - (q[3] - q[1]) * (x - q[0]);
    const d2 = (q[4] - q[2]) * (y - q[3]) - (q[5] - q[3]) * (x - q[2]);
    const d3 = (q[0] - q[4]) * (y - q[5]) - (q[1] - q[5]) * (x - q[4]);
    if ((d1 >= 0 && d2 >= 0 && d3 >= 0) || (d1 <= 0 && d2 <= 0 && d3 <= 0)) return true;
  }
  return false;
}
function hullDistance(h, x, y) {  // 0 inside a convex outline (counter-clockwise), else the distance to it
  let inside = h.length >= 3, best = Infinity;
  for (let i = 0; i < h.length; i++) {
    const a = h[i], b = h[(i + 1) % h.length], ex = b[0] - a[0], ey = b[1] - a[1];
    if (ex * (y - a[1]) - ey * (x - a[0]) < 0) inside = false;
    const t = Math.max(0, Math.min(1, ((x - a[0]) * ex + (y - a[1]) * ey) / Math.max(ex * ex + ey * ey, 1e-12)));
    best = Math.min(best, Math.hypot(x - a[0] - t * ex, y - a[1] - t * ey));
  }
  return inside ? 0 : best;
}
const isPiece = p => p.kind === "furniture" && !p.hidden && p.hull.length >= 3;
// Where a floor point of the plan is: its room, and the piece of furniture it is on or next to (the service's Scene.locate).
function place(x, y) {
  const plan = scan.plan();
  const room = plan.rooms.find(r => inTriangles(r.triangles, x, y));
  let piece = null, dist = 0.45;
  plan.parts.forEach((p, i) => {
    if (!isPiece(p) || p.z[0] > 1.2) return;  // a wall cabinet is not a place a body is at
    const d = hullDistance(p.hull, x, y);
    if (d < dist) { dist = d; piece = {index: i, part: p, on: d === 0}; }
  });
  return {room: room ? room.name : null, piece};
}
const placeText = pl => (pl.piece ? `${pl.piece.on ? "on" : "at"} the ${pl.piece.part.label}` : pl.room ? "on free floor" : "outside the plan") + (pl.room ? `, ${pl.room}` : "");
const placeName = p => p?.label || p?.room || "an unknown place";

// Where the walked and dwell cells of the room model fall on the plan at the current pose.
function floorUse() {
  const r = S.room; if (!r) return null;
  const tally = (cells, w) => {
    const out = {free: 0, furniture: 0, outside: 0, total: 0};
    for (const c of cells) { const pl = place(...scan.toPlan(c[0], c[1])); out.total += c[w]; out[!pl.room ? "outside" : pl.piece?.on ? "furniture" : "free"] += c[w]; }
    return out;
  };
  return {walked: tally(r.walked, 3), dwell: tally(r.dwell, 2)};
}

// ---- 3D ----------------------------------------------------------------------------------------

function softDot() {
  const c = document.createElement("canvas"); c.width = c.height = 64;
  const g = c.getContext("2d"), gr = g.createRadialGradient(32, 32, 0, 32, 32, 32);
  gr.addColorStop(0, "rgba(255,255,255,1)"); gr.addColorStop(0.45, "rgba(255,255,255,.9)"); gr.addColorStop(1, "rgba(255,255,255,0)");
  g.fillStyle = gr; g.fillRect(0, 0, 64, 64);
  return new THREE.CanvasTexture(c);
}

function initThree() {
  THREE.Object3D.DEFAULT_UP.set(0, 0, 1);
  const el = $("twin3d");
  const renderer = new THREE.WebGLRenderer({antialias: true, alpha: true});
  renderer.setPixelRatio(Math.min(devicePixelRatio || 1, 2));
  renderer.shadowMap.enabled = true; renderer.shadowMap.type = THREE.PCFSoftShadowMap; renderer.shadowMap.autoUpdate = false;
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  el.prepend(renderer.domElement);
  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(42, 1, 0.05, 80);
  const controls = new OrbitControls(camera, renderer.domElement);
  controls.enableDamping = true; controls.dampingFactor = 0.1; controls.maxPolarAngle = Math.PI * 0.495; controls.minDistance = 0.6; controls.maxDistance = 22;
  controls.addEventListener("change", () => { S.dirty = true; });
  const hemi = new THREE.HemisphereLight("#eef3ff", "#3a342a", 1), sun = new THREE.DirectionalLight("#fff1dc", 2);
  sun.castShadow = true; sun.shadow.mapSize.set(2048, 2048); sun.shadow.bias = -0.0004; sun.shadow.normalBias = 0.02;
  scene.add(hemi, sun, sun.target);
  const world = new THREE.Group(), radar = new THREE.Group();
  radar.matrixAutoUpdate = false;
  scene.add(world, radar);
  S.three = {el, renderer, scene, camera, controls, hemi, sun, world, radar, dot: softDot(), ray: new THREE.Raycaster(), parts: [], pool: {}, clock: new THREE.Clock(), lastDraw: 0};
  theme();
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => { theme(); S.fixedKey = ""; drawPlan(); });
  const dom = renderer.domElement;
  dom.addEventListener("pointermove", onHover3d);
  dom.addEventListener("pointerleave", () => { $("twintip").hidden = true; setHover(null); });
  dom.addEventListener("contextmenu", onMenu3d);
  new ResizeObserver(() => { resize3d(); S.fixedKey = ""; drawPlan(); }).observe(el);
}

// The stage takes the page's theme: daylight on a light page, dusk on a dark one.
function theme() {
  const T = S.three, d = dark();
  T.hemi.intensity = d ? 0.5 : 1.15; T.sun.intensity = d ? 1.2 : 2.3; T.renderer.toneMappingExposure = d ? 0.95 : 1.05;
  T.renderer.shadowMap.needsUpdate = true; S.dirty = true;
}

function resize3d() {
  const T = S.three; if (!T) return;
  const w = T.el.clientWidth, h = T.el.clientHeight; if (!w || !h) return;
  T.renderer.setSize(w, h, false); T.camera.aspect = w / h; T.camera.updateProjectionMatrix(); S.dirty = true;
}

const MATERIAL = {
  wall: {roughness: 0.92}, door: {roughness: 0.7}, floor: {roughness: 0.78}, ceiling: {roughness: 1},
  sofa: {roughness: 0.95}, chair: {roughness: 0.85}, table: {roughness: 0.55}, cabinet: {roughness: 0.6},
  television: {roughness: 0.25, metalness: 0.4}, appliance: {roughness: 0.35, metalness: 0.5},
};

// One mesh per named part, so a part can fade, light up, move and answer the mouse by itself.
function buildRoom() {
  const T = S.three, m = scan.mesh(), info = scan.info();
  if (S.built === info.version) return;
  const first = S.built === null;
  S.built = info.version;
  for (const p of T.parts) { p.mesh.geometry.dispose(); p.mesh.material.dispose(); }
  T.world.clear(); T.parts = [];
  const byPart = info.parts.map(() => []);
  for (let t = 0; t < m.p.length; t++) byPart[m.p[t]].push(t);
  info.parts.forEach((p, i) => {
    const pos = new Float32Array(byPart[i].length * 9);
    byPart[i].forEach((t, k) => { for (let c = 0; c < 3; c++) { const v = m.f[3 * t + c] * 3; pos[9 * k + 3 * c] = m.v[v] / 1000; pos[9 * k + 3 * c + 1] = m.v[v + 1] / 1000; pos[9 * k + 3 * c + 2] = m.v[v + 2] / 1000; } });
    const g = new THREE.BufferGeometry();
    g.setAttribute("position", new THREE.BufferAttribute(pos, 3)); g.computeVertexNormals();
    const mat = new THREE.MeshStandardMaterial({color: new THREE.Color(p.color[0] / 255, p.color[1] / 255, p.color[2] / 255), side: THREE.DoubleSide,
      transparent: p.kind !== "furniture" && p.kind !== "floor", ...(MATERIAL[p.category] || {roughness: 0.8})});
    const mesh = new THREE.Mesh(g, mat);
    mesh.castShadow = p.kind === "furniture" || p.kind === "wall"; mesh.receiveShadow = p.kind !== "ceiling";
    mesh.userData.part = i; mesh.visible = !p.hidden;
    T.world.add(mesh);
    T.parts.push({mesh, part: p, centre: [(p.min[0] + p.max[0]) / 2, (p.min[1] + p.max[1]) / 2, (p.min[2] + p.max[2]) / 2], fade: 1});
  });
  const c = [(info.min[0] + info.max[0]) / 2, (info.min[1] + info.max[1]) / 2, 0.9], size = Math.hypot(info.max[0] - info.min[0], info.max[1] - info.min[1]);
  T.centre = c; T.size = size;
  T.sun.position.set(c[0] - size * 0.45, c[1] - size * 0.3, size * 1.1); T.sun.target.position.set(c[0], c[1], 0);
  Object.assign(T.sun.shadow.camera, {left: -size, right: size, top: size, bottom: -size, near: 0.1, far: size * 4}); T.sun.shadow.camera.updateProjectionMatrix();
  T.renderer.shadowMap.needsUpdate = true;
  if (first) { setCamera("persp"); buildRadarRig(); }
  S.fixedKey = ""; S.dirty = true;
}

function setCamera(kind) {
  const T = S.three, c = T.centre, d = T.size, p = scan.pose(), {b} = scan.axes();
  const eye = {persp: [c[0] + d * 0.75, c[1] - d * 0.85, d * 0.95], top: [c[0], c[1] - 0.01, d * 1.45], side: [c[0] + d * 1.3, c[1], d * 0.35],
               radar: [p.x + b[0] * 0.1, p.y + b[1] * 0.1, p.z + 0.12]}[kind];  // just ahead of the board: behind it is a wall or a piece
  T.camera.position.set(...eye);
  T.controls.target.set(...(kind === "radar" ? [p.x + b[0] * 2.5, p.y + b[1] * 2.5, p.z - 0.25] : [c[0], c[1], kind === "top" ? 0 : 0.7]));
  T.inside = kind === "radar";  // seen from inside, no wall is in the way
  T.controls.update(); S.dirty = true;
}

// A wall that stands between the camera and the room fades, so the room is always open to the eye.
function fadeWalls() {
  const T = S.three, cam = T.camera.position, c = T.centre;
  const vx = cam.x - c[0], vy = cam.y - c[1], vn = Math.hypot(vx, vy) || 1, steep = cam.z / Math.hypot(vn, cam.z);
  let moving = false;
  for (const q of T.parts) {
    if (q.part.hidden) continue;
    let want = 1;
    if (q.part.kind === "ceiling") want = S.layers.ceiling ? 0.9 : 0;
    else if (q.part.kind === "wall" || q.part.kind === "door") {
      const ox = q.centre[0] - c[0], oy = q.centre[1] - c[1], on = Math.hypot(ox, oy) || 1;
      want = steep > 0.93 || T.inside ? 1 : (ox * vx + oy * vy) / (on * vn) > 0.12 ? 0.05 : 1;  // > 0: the wall is on the camera's side
    } else continue;
    if (Math.abs(want - q.fade) < 0.01) { q.fade = want; } else { q.fade += (want - q.fade) * 0.25; moving = true; }
    q.mesh.material.opacity = q.fade; q.mesh.visible = q.fade > 0.02; q.mesh.material.depthWrite = q.fade > 0.6;
    const cast = q.part.kind === "wall" && q.fade > 0.6;
    if (q.mesh.castShadow !== cast) { q.mesh.castShadow = cast; T.renderer.shadowMap.needsUpdate = true; }
  }
  return moving;
}

function line(points, color, opacity = 1) {
  const g = new THREE.BufferGeometry().setFromPoints(points.map(p => new THREE.Vector3(...p)));
  return new THREE.LineSegments(g, new THREE.LineBasicMaterial({color, transparent: opacity < 1, opacity, depthWrite: false}));
}
function disposeGroup(g) { g.traverse(o => { o.geometry?.dispose(); if (o.material && !o.userData.shared) o.material.dispose(); }); g.clear(); }

// Everything the radar measured, in the radar's frame. The group's matrix is the pose.
function buildRadarRig() {
  const T = S.three, R = T.radar, P = T.pool = {};
  R.clear();
  const board = new THREE.Mesh(new THREE.BoxGeometry(0.07, 0.012, 0.07), new THREE.MeshStandardMaterial({color: C.radar, emissive: C.radar, emissiveIntensity: 0.7}));
  // the first metre of the field of view only: the full frame would cross the walls and the ceiling
  const corner = (sa, se) => [Math.cos(se * FOV_EL) * Math.sin(sa * FOV_AZ), Math.cos(se * FOV_EL) * Math.cos(sa * FOV_AZ), Math.sin(se * FOV_EL)];
  const seg = [];
  for (const sa of [-1, 1]) for (const se of [-1, 1]) seg.push([0, 0, 0], corner(sa, se));
  for (const [a, b] of [[[-1, -1], [-1, 1]], [[-1, 1], [1, 1]], [[1, 1], [1, -1]], [[1, -1], [-1, -1]]]) seg.push(corner(...a), corner(...b));
  P.rings = new THREE.Group();
  const N = 4000, pg = new THREE.BufferGeometry();
  pg.setAttribute("position", new THREE.BufferAttribute(new Float32Array(N * 3), 3));
  pg.setAttribute("color", new THREE.BufferAttribute(new Float32Array(N * 3), 3));
  pg.setDrawRange(0, 0);
  P.points = new THREE.Points(pg, new THREE.PointsMaterial({size: 0.08, map: T.dot, vertexColors: true, transparent: true, depthWrite: false, sizeAttenuation: true}));
  P.points.frustumCulled = false;
  P.bodies = new THREE.Group(); P.cells = new THREE.Group(); P.image = new THREE.Group(); P.reflect = new THREE.Group();
  // what the radar sees now turns with the rotor; the room model was built at 0 deg and stays there
  P.live = new THREE.Group();
  P.live.add(board, line(seg, C.radar, 0.7), P.rings, P.points, P.bodies);
  R.add(P.live, P.image, P.cells, P.reflect);
  P.world = new THREE.Group(); T.scene.add(P.world);  // what is stored in the plan's frame: journal paths, radar-to-surface lines
  applyPose(); drawSlow();
}

function applyPose() {
  const T = S.three, P = T?.pool; if (!P?.points) return;
  const p = scan.pose(), {s, b} = scan.axes();
  T.radar.matrix.makeBasis(new THREE.Vector3(s[0], s[1], 0), new THREE.Vector3(b[0], b[1], 0), new THREE.Vector3(0, 0, 1)).setPosition(p.x, p.y, p.z);
  T.radar.matrixWorldNeedsUpdate = true;
  // range arcs lie on the floor of the plan, which is below the radar by its height
  const floor = P.floor = -p.z + 0.012, rMax = S.hello?.settings.r_max_m || 5, pts = [];
  for (let r = 1; r <= rMax; r++) for (let k = 0; k < 48; k++) {
    const a0 = -FOV_AZ + 2 * FOV_AZ * k / 48, a1 = -FOV_AZ + 2 * FOV_AZ * (k + 1) / 48;
    pts.push([r * Math.sin(a0), r * Math.cos(a0), floor], [r * Math.sin(a1), r * Math.cos(a1), floor]);
  }
  pts.push([0, 0, floor], [rMax * Math.sin(-FOV_AZ), rMax * Math.cos(FOV_AZ), floor], [0, 0, floor], [rMax * Math.sin(FOV_AZ), rMax * Math.cos(FOV_AZ), floor], [0, 0, floor], [0, 0, 0]);
  disposeGroup(P.rings); P.rings.add(line(pts, C.radar, 0.75));
  S.dirty = true;
}

// The slow layers: cells, the radar's static image, reflectors, journal paths. Redrawn when their data or the pose changes.
function drawSlow() {
  const T = S.three, P = T?.pool, r = S.room; if (!P?.cells) return;
  disposeGroup(P.cells); disposeGroup(P.image); disposeGroup(P.reflect); disposeGroup(P.world);
  S.dirty = true;
  if (S.layers.paths) for (const ev of S.paths) {
    const pts = []; for (let i = 1; i < ev.line.length; i++) pts.push([ev.line[i - 1][0], ev.line[i - 1][1], 0.02], [ev.line[i][0], ev.line[i][1], 0.02]);
    if (pts.length) P.world.add(line(pts, C.path, 0.55));
  }
  if (!r) return;
  const z = P.floor;
  const tiles = (cells, w, lo, hi, colorOf, lift, size, opacity) => {
    if (!cells.length) return;
    const im = new THREE.InstancedMesh(new THREE.PlaneGeometry(size, size), new THREE.MeshBasicMaterial({transparent: true, opacity, depthWrite: false, side: THREE.DoubleSide}), cells.length);
    const M = new THREE.Matrix4(), col = new THREE.Color();
    cells.forEach((c, i) => {
      M.makeTranslation(c[0], c[1], z + lift); im.setMatrixAt(i, M);
      const k = colorOf(Math.max(0, Math.min(1, (Math.log10(Math.max(c[w], 1)) - lo) / (hi - lo))));
      im.setColorAt(i, col.setRGB(k[0] / 255, k[1] / 255, k[2] / 255, THREE.SRGBColorSpace));
    });
    P.cells.add(im);
  };
  if (S.layers.walked) {
    const sum = new Map();  // walked cells have a height: add them up per floor cell
    for (const c of r.walked) { const k = c[0] + "," + c[1]; sum.set(k, (sum.get(k) || 0) + c[3]); }
    tiles([...sum].map(([k, n]) => [...k.split(",").map(Number), n]), 2, 0.7, 3.3, t => [120 - 110 * t, 170 - 60 * t, 215], 0.004, r.voxel_m * 0.9, 0.5);
  }
  if (S.layers.dwell) tiles(r.dwell, 2, 1, 4.5, t => ramp(t), 0.008, r.voxel_m * 0.6, 0.85);
  if (S.layers.image && r.image) {
    // range x sin(azimuth) image as a fan on the floor; weak cells are clear
    const im = r.image, nr = im.ranges.length, nt = im.sin.length, pos = new Float32Array(nr * nt * 3), col = new Float32Array(nr * nt * 4), idx = [];
    for (let i = 0; i < nr; i++) for (let j = 0; j < nt; j++) {
      const k = i * nt + j, sn = im.sin[j], t = Math.max(0, (im.db[i][j] - 8) / 30), c = ramp(t);
      pos[3 * k] = im.ranges[i] * sn; pos[3 * k + 1] = im.ranges[i] * Math.sqrt(1 - sn * sn); pos[3 * k + 2] = z + 0.016;
      col[4 * k] = c[0] / 255; col[4 * k + 1] = c[1] / 255; col[4 * k + 2] = c[2] / 255; col[4 * k + 3] = Math.abs(sn) > 0.87 ? 0 : Math.min(0.9, t * 1.6);
      if (i + 1 < nr && j + 1 < nt) idx.push(k, k + 1, k + nt, k + 1, k + nt + 1, k + nt);
    }
    const g = new THREE.BufferGeometry();
    g.setAttribute("position", new THREE.BufferAttribute(pos, 3)); g.setAttribute("color", new THREE.BufferAttribute(col, 4)); g.setIndex(idx);
    P.image.add(new THREE.Mesh(g, new THREE.MeshBasicMaterial({vertexColors: true, transparent: true, depthWrite: false, side: THREE.DoubleSide})));
  }
  if (S.layers.reflectors) {
    const fx = S.fusion?.reflectors || [], p = scan.pose(), same = S.fusion && JSON.stringify(S.fusion.pose) === JSON.stringify(p);
    for (const q of r.reflectors) {
      const f = fx.find(e => e.range_m === q.range_m && e.az_deg === q.az_deg && e.el_deg === q.el_deg), color = C[f?.match || "none"];
      const d = new THREE.Mesh(new THREE.OctahedronGeometry(0.035 + 0.04 * q.share), new THREE.MeshBasicMaterial({color}));
      d.position.set(q.x, q.y, q.z);
      // the cell the object can be anywhere in: 15 deg sideways, 58 deg in height, at this range
      const arc = [], pol = (az, el) => [q.range_m * Math.cos(el) * Math.sin(az), q.range_m * Math.cos(el) * Math.cos(az), q.range_m * Math.sin(el)];
      const az = q.az_deg * Math.PI / 180, elv = q.el_deg * Math.PI / 180, D = Math.PI / 180, lim = e => Math.max(-1.55, Math.min(1.55, e));
      for (let a = -7.5; a < 7.5; a += 2.5) arc.push(pol(az + a * D, elv), pol(az + (a + 2.5) * D, elv));
      for (let e = -29; e < 29; e += 5.8) arc.push(pol(az, lim(elv + e * D)), pol(az, lim(elv + (e + 5.8) * D)));
      P.reflect.add(d, line(arc, color, 0.6));
      if (f?.point && same) P.world.add(line([[p.x, p.y, p.z], f.point], color, 0.6));
    }
  }
}

// A label is drawn once per text and kept: a radar frame must not make new textures.
function label(text, color) {
  const key = color + text;
  let tex = S.sprites.get(key);
  if (!tex) {
    const c = document.createElement("canvas"), g = c.getContext("2d"), font = "600 28px system-ui, sans-serif";
    g.font = font; c.width = Math.ceil(g.measureText(text).width) + 28; c.height = 44;
    g.font = font; g.fillStyle = "rgba(17,21,28,.82)"; g.beginPath(); g.roundRect(0, 0, c.width, c.height, 12); g.fill();
    g.fillStyle = "#fff"; g.textBaseline = "middle"; g.fillText(text, 14, 23);
    g.fillStyle = color; g.fillRect(0, 40, c.width, 4);
    tex = new THREE.CanvasTexture(c); tex.userData = {w: c.width / 44};
    if (S.sprites.size > 300) { for (const t of S.sprites.values()) t.dispose(); S.sprites.clear(); }
    S.sprites.set(key, tex);
  }
  const sp = new THREE.Sprite(new THREE.SpriteMaterial({map: tex, transparent: true, depthTest: false}));
  sp.scale.set(tex.userData.w * 0.24, 0.24, 1); sp.renderOrder = 10;
  return sp;
}

// The fast layer: points, tracks, still targets. One buffer update and a few small objects per radar frame.
function drawLive() {
  const T = S.three, P = T?.pool, m = S.last; if (!P?.points || !m) return;
  const pos = P.points.geometry.attributes.position, col = P.points.geometry.attributes.color, mv = new THREE.Color(C.moving), st = new THREE.Color(C.static);
  let n = 0;
  if (S.layers.points) for (const pts of S.trail) for (const p of pts) {
    if (n >= pos.count) break;
    pos.setXYZ(n, p[0], p[1], p[2]); const c = p[5] ? mv : st; col.setXYZ(n, c.r, c.g, c.b); n++;
  }
  P.points.geometry.setDrawRange(0, n); pos.needsUpdate = col.needsUpdate = true;
  disposeGroup(P.bodies); S.pulse = [];
  const lit = new Set();
  if (S.layers.tracks) {
    const z = P.floor, ring = (x, y, r, color, opacity = 0.95) => {
      const q = new THREE.Mesh(new THREE.RingGeometry(r * 0.8, r, 36), new THREE.MeshBasicMaterial({color, transparent: true, opacity, side: THREE.DoubleSide, depthWrite: false}));
      q.position.set(x, y, z + 0.02); P.bodies.add(q); return q;
    };
    for (const t of m.tracks || []) {
      const color = trackColor(t.id), lo = t.z_lo ?? -0.15, hi = Math.max(t.z_hi ?? 0.15, lo + 0.35), alpha = t.shadow ? 0.25 : 0.85;
      const cap = new THREE.Mesh(new THREE.CapsuleGeometry(0.16, Math.max(0.05, hi - lo - 0.32), 4, 12),
        new THREE.MeshStandardMaterial({color, emissive: color, emissiveIntensity: 0.35, transparent: true, opacity: alpha, roughness: 0.5}));
      cap.rotation.x = Math.PI / 2; cap.position.set(t.x, t.y, (lo + hi) / 2); P.bodies.add(cap);
      ring(t.x, t.y, 0.3, color, alpha);
      const pts = [[t.x, t.y, z + 0.03], [t.x + t.vx, t.y + t.vy, z + 0.03]];
      for (let i = 1; i < (t.trail?.length || 0); i++) pts.push([t.trail[i - 1][0], t.trail[i - 1][1], z + 0.03], [t.trail[i][0], t.trail[i][1], z + 0.03]);
      P.bodies.add(line(pts, color, alpha));
      if (S.layers.labels && !t.shadow) { const lab = label(`#${t.id} ${t.speed_ms < 0.25 ? "in place" : t.speed_ms.toFixed(1) + " m/s"}`, color); lab.position.set(t.x, t.y, hi + 0.25); P.bodies.add(lab); }
    }
    for (const t of m.targets || []) if (t.kind === "still") {
      if (t.echo || t.regular) { ring(t.x, t.y, 0.14, C.static, 0.5); continue; }  // a second return of a body, or a machine: a faint mark, no person
      const rate = t.breath_per_min || t.echo_repeat_per_min, color = rate ? C.still : C.presence, pl = place(...scan.toPlan(...scan.turnXY(t.x, t.y, turnNow())));
      S.pulse.push({mesh: ring(t.x, t.y, 0.26, color), rate: rate || 0});
      const beam = new THREE.Mesh(new THREE.CylinderGeometry(0.02, 0.02, Math.max(0.01, -z), 8), new THREE.MeshBasicMaterial({color, transparent: true, opacity: 0.6, depthWrite: false}));
      beam.rotation.x = Math.PI / 2; beam.position.set(t.x, t.y, z / 2); P.bodies.add(beam);
      if (pl.piece) lit.add(pl.piece.index);
      if (S.layers.labels) { const lab = label(`still${rate ? " · " + Math.round(rate) + "/min" : ""}${pl.piece ? " · " + pl.piece.part.label : ""}`, color); lab.position.set(t.x, t.y, 0.3); P.bodies.add(lab); }
    }
    for (const p of m.parked || []) ring(p.x, p.y, 0.2, C.presence, 0.45);
  }
  if (lit.size !== S.lit.size || [...lit].some(i => !S.lit.has(i))) { S.lit = lit; S.fixedKey = ""; }
  P.live.rotation.z = scan.turnLocal(turnNow());  // the room model's layers stay at 0 deg
  S.dirty = true;
}

function setHover(i) { if (S.hover !== i) { S.hover = i; S.fixedKey = ""; S.dirty = true; drawPlan(); } }

function hit3d(ev) {
  const T = S.three, r = T.renderer.domElement.getBoundingClientRect();
  T.ray.setFromCamera(new THREE.Vector2((ev.clientX - r.left) / r.width * 2 - 1, -(ev.clientY - r.top) / r.height * 2 + 1), T.camera);
  const hit = T.ray.intersectObjects(T.parts.filter(q => q.fade > 0.6 && !q.part.hidden).map(q => q.mesh), false)[0];
  return hit ? {index: hit.object.userData.part, part: T.parts[hit.object.userData.part].part, point: hit.point, rect: r} : null;
}

function onHover3d(ev) {
  if (ev.buttons) return;  // the camera is being moved
  const h = hit3d(ev), tip = $("twintip");
  if (!h) { tip.hidden = true; setHover(null); return; }
  const [rx, ry] = scan.toRadar(h.point.x, h.point.y), range = Math.hypot(rx, ry, h.point.z - scan.pose().z), az = Math.atan2(rx, ry) * 180 / Math.PI, p = h.part;
  tip.hidden = false; tip.style.left = ev.clientX - h.rect.left + 14 + "px"; tip.style.top = ev.clientY - h.rect.top + 14 + "px";
  tip.innerHTML = `<b>${esc(p.label)}</b>${p.room && p.kind === "furniture" ? " · " + esc(p.room) : ""}<br>${range.toFixed(2)} m from the radar, ${az.toFixed(0)}°${Math.abs(az) > 60 ? " (outside its view)" : ""}`;
  setHover(p.kind === "furniture" ? h.index : null);
}

function animate(now) {
  S.raf = requestAnimationFrame(animate);
  const T = S.three; if (!T || !S.on || document.hidden || now - T.lastDraw < 33) return;
  const moved = T.controls.update(), fading = fadeWalls(), t = T.clock.getElapsedTime();
  for (const q of S.pulse) if (q.rate) { q.mesh.scale.setScalar(1 + 0.22 * Math.sin(t * 2 * Math.PI * q.rate / 60)); S.dirty = true; }
  if (!S.dirty && !moved && !fading) return;  // nothing changed: keep the last picture
  for (const q of T.parts) if (q.part.kind === "furniture") {
    const i = q.mesh.userData.part, lit = S.lit.has(i), hov = S.hover === i;
    q.mesh.material.emissive.set(lit ? C.still : hov ? "#5b8cff" : "#000000"); q.mesh.material.emissiveIntensity = lit ? 0.3 : hov ? 0.35 : 0;
  }
  S.dirty = false; T.lastDraw = now;
  T.renderer.render(T.scene, T.camera);
}

// ---- 2D floor plan -----------------------------------------------------------------------------

const ROOM_TINT = {light: ["#f4ead9", "#e6efe6", "#e8e6f1", "#f1e6e6", "#e3edf2", "#efefe2"], dark: ["#2b2721", "#222b24", "#26243a", "#2e2323", "#1f2a30", "#2a2a1f"]};

function planFit(c) {
  const r = c.getBoundingClientRect(), d = devicePixelRatio || 1;
  if (c.width !== Math.round(r.width * d) || c.height !== Math.round(r.height * d)) { c.width = Math.round(r.width * d); c.height = Math.round(r.height * d); S.fixedKey = ""; }
  const plan = scan.plan(), pad = 22, w = plan.max[0] - plan.min[0], h = plan.max[1] - plan.min[1];
  const k = Math.min((r.width - 2 * pad) / w, (r.height - 2 * pad) / h);
  S.planView = {k, ox: (r.width - w * k) / 2 - plan.min[0] * k, oy: (r.height + h * k) / 2 + plan.min[1] * k, W: r.width, H: r.height, d};
}
const PX = x => S.planView.ox + x * S.planView.k, PY = y => S.planView.oy - y * S.planView.k;
const at = (x, y) => { const v = scan.toPlan(x, y); return [PX(v[0]), PY(v[1])]; };
// the newest frame's rotor turn (0 without a rotor): live data is in the turned radar's frame
const turnNow = () => S.last?.rotor?.turn_deg || 0;
const atLive = (x, y) => at(...scan.turnXY(x, y, turnNow()));

// Everything on the plan that does not change with a radar frame, drawn once into its own canvas.
function drawFixed() {
  const V = S.planView, plan = scan.plan(), p = scan.pose(), L = S.layers, D = dark();
  const key = [plan.version, JSON.stringify(p), S.room?.frames, S.hover, [...S.lit], JSON.stringify(L), V.W, V.H, S.paths.length, S.drag?.dx, S.drag?.dy, S.edit, D].join("|");
  if (S.fixedKey === key) return;
  S.fixedKey = key;
  const c = S.fixed || (S.fixed = document.createElement("canvas"));
  c.width = Math.round(V.W * V.d); c.height = Math.round(V.H * V.d);
  const g = c.getContext("2d"); g.setTransform(V.d, 0, 0, V.d, 0, 0);
  const poly = pts => { g.beginPath(); pts.forEach((v, n) => (n ? g.lineTo(PX(v[0]), PY(v[1])) : g.moveTo(PX(v[0]), PY(v[1])))); g.closePath(); };
  const ink = css("--ink"), wall = D ? "#aeb6c6" : "#3d4458";
  plan.rooms.forEach((r, i) => {
    g.fillStyle = g.strokeStyle = ROOM_TINT[D ? "dark" : "light"][i % 6]; g.lineWidth = 0.8;
    for (const t of r.triangles) { poly([[t[0], t[1]], [t[2], t[3]], [t[4], t[5]]]); g.fill(); g.stroke(); }
  });
  plan.parts.forEach((q, i) => {
    if (!isPiece(q)) return;
    const high = q.z[0] > 1.2, off = S.drag?.piece === i ? [S.drag.dx, S.drag.dy] : [0, 0];
    poly(q.hull.map(v => [v[0] + off[0], v[1] + off[1]]));
    g.fillStyle = S.lit.has(i) ? "rgba(0,158,115,.5)" : S.hover === i ? "rgba(91,140,255,.45)" : high ? "rgba(0,0,0,0)" : D ? "rgba(190,180,160,.22)" : "rgba(120,112,98,.3)";
    g.fill(); g.setLineDash(high ? [4, 3] : []); g.strokeStyle = q.edited ? css("--accent") : D ? "#8d8676" : "#6b6456"; g.lineWidth = q.edited ? 1.6 : 1; g.stroke(); g.setLineDash([]);
  });
  if (L.walked && S.room) {
    const sum = new Map(); for (const w of S.room.walked) { const k = w[0] + "," + w[1]; sum.set(k, (sum.get(k) || 0) + w[3]); }
    for (const [k, n] of sum) { const v = at(...k.split(",").map(Number)); g.fillStyle = `rgba(0,114,178,${Math.min(0.7, 0.1 + 0.22 * Math.log10(n))})`; g.beginPath(); g.arc(v[0], v[1], S.room.voxel_m * V.k * 0.45, 0, 7); g.fill(); }
  }
  if (L.image && S.room?.image) {
    const im = S.room.image, nr = im.ranges.length, nt = im.sin.length, dr = im.ranges[1] - im.ranges[0];
    for (let i = 0; i < nr; i++) for (let j = 0; j < nt - 1; j++) {
      const db = im.db[i][j]; if (db < 10 || Math.abs(im.sin[j]) > 0.87) continue;
      const t = (db - 8) / 30, col = ramp(t), r0 = im.ranges[i] - dr / 2, r1 = im.ranges[i] + dr / 2, s0 = im.sin[j], s1 = im.sin[j + 1];
      g.fillStyle = `rgba(${col[0] | 0},${col[1] | 0},${col[2] | 0},${Math.min(0.85, t * 1.5)})`;
      g.beginPath(); [[r0, s0], [r1, s0], [r1, s1], [r0, s1]].forEach(([r, sn], n) => { const v = at(r * sn, r * Math.sqrt(1 - sn * sn)); n ? g.lineTo(...v) : g.moveTo(...v); }); g.fill();
    }
  }
  if (L.dwell && S.room) for (const d of S.room.dwell) {
    const v = at(d[0], d[1]), t = Math.max(0, (Math.log10(d[2]) - 1) / 3.5), col = ramp(t);
    g.fillStyle = `rgba(${col[0] | 0},${col[1] | 0},${col[2] | 0},.85)`; g.beginPath(); g.arc(v[0], v[1], 2.5 + 7 * t, 0, 7); g.fill();
  }
  if (L.paths) { g.strokeStyle = C.path; g.globalAlpha = 0.5; g.lineWidth = 1.5; for (const ev of S.paths) { g.beginPath(); ev.line.forEach((q, n) => (n ? g.lineTo(PX(q[0]), PY(q[1])) : g.moveTo(PX(q[0]), PY(q[1])))); g.stroke(); } g.globalAlpha = 1; }
  // walls on top of the data, so a return outside the room reads as "through a wall"
  g.fillStyle = g.strokeStyle = wall; g.lineWidth = 0.6;
  for (const q of plan.parts) if (q.kind === "wall") for (const t of q.triangles || []) { poly([[t[0], t[1]], [t[2], t[3]], [t[4], t[5]]]); g.fill(); g.stroke(); }
  for (const q of plan.parts) for (const o of q.openings || []) {  // a doorway is a gap in the wall, a window is a light line in it
    g.strokeStyle = o.kind === "doorway" ? css("--card") : "#9fc5e8"; g.lineWidth = (o.kind === "doorway" ? 0.115 : 0.05) * V.k;
    g.beginPath(); g.moveTo(PX(o.from[0]), PY(o.from[1])); g.lineTo(PX(o.to[0]), PY(o.to[1])); g.stroke();
  }
  for (const q of plan.parts) if (q.kind === "door" && q.hull.length >= 2) {
    g.strokeStyle = "#8a6f4d"; g.lineWidth = 2; g.beginPath(); g.moveTo(PX(q.hull[0][0]), PY(q.hull[0][1])); g.lineTo(PX(q.hull.at(-1)[0]), PY(q.hull.at(-1)[1])); g.stroke();
  }
  if (L.labels) {
    g.textAlign = "center"; g.textBaseline = "middle";
    for (const r of plan.rooms) {
      let cx = 0, cy = 0, a = 0;
      for (const t of r.triangles) { const w = Math.abs((t[2] - t[0]) * (t[5] - t[1]) - (t[3] - t[1]) * (t[4] - t[0])); cx += w * (t[0] + t[2] + t[4]) / 3; cy += w * (t[1] + t[3] + t[5]) / 3; a += w; }
      g.font = "600 11px system-ui"; g.lineWidth = 3; g.strokeStyle = css("--card"); g.strokeText(r.name, PX(cx / a), PY(cy / a)); g.fillStyle = css("--muted"); g.fillText(r.name, PX(cx / a), PY(cy / a));
    }
    g.font = "10px system-ui"; g.fillStyle = ink;
    plan.parts.forEach((q, i) => {  // a name only where it fits its piece, or under the mouse
      if (!isPiece(q) || q.z[0] > 1.2) return;
      const xs = q.hull.map(v => v[0]), ys = q.hull.map(v => v[1]);
      if (g.measureText(q.label).width + 4 > (Math.max(...xs) - Math.min(...xs)) * V.k && S.hover !== i) return;
      g.fillText(q.label, PX((Math.max(...xs) + Math.min(...xs)) / 2), PY((Math.max(...ys) + Math.min(...ys)) / 2));
    });
  }
  // the radar: field of view and 1 m arcs, the body, and in edit mode the turn handle
  const rMax = S.hello?.settings.r_max_m || 5, {b} = scan.axes();
  g.strokeStyle = "rgba(200,130,0,.7)"; g.lineWidth = 1; g.setLineDash([5, 4]);
  for (let r = 1; r <= rMax; r++) { g.beginPath(); for (let k = 0; k <= 40; k++) { const a = -FOV_AZ + 2 * FOV_AZ * k / 40, v = at(r * Math.sin(a), r * Math.cos(a)); k ? g.lineTo(...v) : g.moveTo(...v); } g.stroke(); }
  for (const sg of [-1, 1]) { g.beginPath(); g.moveTo(PX(p.x), PY(p.y)); g.lineTo(...at(sg * rMax * Math.sin(FOV_AZ), rMax * Math.cos(FOV_AZ))); g.stroke(); }
  g.setLineDash([]);
  if (S.room && L.reflectors) for (const q of S.room.reflectors) { const v = at(q.x, q.y); g.fillStyle = "#b42318"; g.beginPath(); g.moveTo(v[0], v[1] - 5); g.lineTo(v[0] + 5, v[1]); g.lineTo(v[0], v[1] + 5); g.lineTo(v[0] - 5, v[1]); g.fill(); }
  const hx = PX(p.x + b[0] * 0.75), hy = PY(p.y + b[1] * 0.75);
  g.strokeStyle = "#b45309"; g.lineWidth = 2; g.beginPath(); g.moveTo(PX(p.x), PY(p.y)); g.lineTo(hx, hy); g.stroke();
  if (S.edit) { g.fillStyle = "#fff"; g.beginPath(); g.arc(hx, hy, 6, 0, 7); g.fill(); g.stroke(); }
  g.fillStyle = "#f59e0b"; g.strokeStyle = "#7c2d12"; g.beginPath(); g.arc(PX(p.x), PY(p.y), 8, 0, 7); g.fill(); g.stroke();
  g.strokeStyle = g.fillStyle = css("--muted"); g.lineWidth = 2; g.beginPath(); g.moveTo(12, V.H - 12); g.lineTo(12 + V.k, V.H - 12); g.stroke();
  g.font = "11px system-ui"; g.textAlign = "left"; g.textBaseline = "middle"; g.fillText("1 m", 16 + V.k, V.H - 12);
}

function drawPlan() {
  const c = $("twinplan");
  if (!c || !S.on || !scan.structured()) return;
  planFit(c);
  const V = S.planView; if (V.W < 60) return;
  drawFixed();
  const g = c.getContext("2d"), m = S.last, L = S.layers;
  g.setTransform(1, 0, 0, 1, 0, 0); g.clearRect(0, 0, c.width, c.height); g.drawImage(S.fixed, 0, 0);
  g.setTransform(V.d, 0, 0, V.d, 0, 0);
  if (!m) return;
  if (L.points) for (const frame of S.trail) for (const q of frame) { const v = atLive(q[0], q[1]); g.fillStyle = q[5] ? "rgba(213,94,0,.8)" : "rgba(110,124,150,.45)"; g.fillRect(v[0] - 1.5, v[1] - 1.5, 3, 3); }
  if (!L.tracks) return;
  g.textAlign = "left"; g.textBaseline = "middle"; g.font = "600 11px system-ui";
  for (const t of m.tracks || []) {
    const col = trackColor(t.id), v = atLive(t.x, t.y);
    g.globalAlpha = t.shadow ? 0.35 : 1; g.strokeStyle = col; g.lineWidth = 2; g.beginPath();
    (t.trail || []).forEach((q, i) => { const u = atLive(q[0], q[1]); i ? g.lineTo(...u) : g.moveTo(...u); }); g.stroke();
    g.fillStyle = col; g.beginPath(); g.arc(v[0], v[1], 7, 0, 7); g.fill();
    g.lineWidth = 3; g.beginPath(); g.moveTo(...v); g.lineTo(...atLive(t.x + t.vx, t.y + t.vy)); g.stroke();
    g.fillStyle = css("--ink"); g.fillText(`#${t.id}`, v[0] + 10, v[1] - 9); g.globalAlpha = 1;
  }
  for (const t of m.targets || []) if (t.kind === "still") {
    const v = atLive(t.x, t.y);
    if (t.echo || t.regular) { g.strokeStyle = C.static; g.lineWidth = 1; g.setLineDash([2, 2]); g.beginPath(); g.arc(v[0], v[1], 5, 0, 7); g.stroke(); g.setLineDash([]); continue; }
    g.strokeStyle = t.breath_per_min || t.echo_repeat_per_min ? C.still : C.presence; g.lineWidth = 2.5; g.beginPath(); g.arc(v[0], v[1], 9, 0, 7); g.stroke();
  }
  for (const q of m.parked || []) { const v = atLive(q.x, q.y); g.setLineDash([3, 3]); g.strokeStyle = C.presence; g.lineWidth = 1.5; g.beginPath(); g.arc(v[0], v[1], 9, 0, 7); g.stroke(); g.setLineDash([]); }
}

// ---- the menu, and the tools that change the plan ----------------------------------------------

function openMenu(x, y, title, items) {
  const el = $("ctx");
  el.innerHTML = `<div class="ctxtitle">${esc(title)}</div>` + items.map((it, i) => it === "-" ? "<hr>" : it.row
    ? `<div class="ctxrow">${it.row.map((b, k) => `<button data-i="${i}" data-k="${k}" class="${b.on ? "on" : ""}">${esc(b.label)}</button>`).join("")}</div>`
    : `<button data-i="${i}" ${it.disabled ? "disabled" : ""} class="${it.danger ? "danger" : ""}">${esc(it.label)}</button>`).join("");
  el.hidden = false;
  const r = el.getBoundingClientRect();
  el.style.left = Math.min(x, innerWidth - r.width - 8) + "px"; el.style.top = Math.min(y, innerHeight - r.height - 8) + "px";
  el.onclick = deps.act(async ev => {
    const b = ev.target.closest("button[data-i]"); if (!b) return;
    const it = items[+b.dataset.i]; closeMenu();
    await (it.row ? it.row[+b.dataset.k].run() : it.run());
  });
}
function closeMenu() { $("ctx").hidden = true; }

async function editPiece(part, changes) {
  await deps.api(`/api/scene/parts/${encodeURIComponent(part.name)}`, changes === null ? {method: "DELETE"} : {method: "PUT", body: changes});
  await scan.load();
}

function pieceMenu(x, y, part) {
  const e = part.edit, turn = d => () => editPiece(part, {yaw_deg: ((e.yaw_deg + d) % 360 + 360) % 360});
  openMenu(x, y, `${part.label} · ${part.room || "no room"}`, [
    {label: "Rename…", run: async () => {
      const name = await deps.ask({title: `Rename the ${part.label}`, text: "The name shows on the plan and in the activity list. Leave it empty for the scanner's name.", ok: "Save", input: "text"});
      if (name !== null) await editPiece(part, {label: name});
    }},
    {row: CLASSES.map(c => ({label: c === "furniture" ? "other" : c, on: part.category === c, run: () => editPiece(part, {category: c})}))},
    "-",
    {label: "Turn 90° left", run: turn(90)}, {label: "Turn 90° right", run: turn(-90)}, {label: "Turn 15° left", run: turn(15)}, {label: "Turn 15° right", run: turn(-15)},
    {label: S.edit ? "Drag it on the plan to move it" : "Move it… (turns on Edit)", disabled: S.edit, run: () => setEdit(true)},
    "-",
    {label: "It is not in the room: hide it", run: () => editPiece(part, {hidden: true})},
    {label: "Back to the scanned place and name", disabled: !part.edited, run: () => editPiece(part, null)},
  ]);
}

function floorMenu(x, y, px, py) {
  const pl = place(px, py), p = scan.pose(), hidden = scan.plan().parts.filter(q => q.kind === "furniture" && q.hidden);
  openMenu(x, y, `${placeText(pl)} · ${px.toFixed(2)}, ${py.toFixed(2)} m`, [
    {label: "The radar is here", run: () => scan.setPose({...p, x: +px.toFixed(2), y: +py.toFixed(2)})},
    {label: "The radar looks at this point", run: () => scan.setPose({...p, yaw_deg: Math.round(Math.atan2(px - p.x, py - p.y) * 180 / Math.PI)})},
    {label: "Copy this position", run: () => navigator.clipboard.writeText(`${px.toFixed(2)}, ${py.toFixed(2)}`).then(() => deps.toast("Position copied."))},
    ...(hidden.length ? ["-", ...hidden.map(q => ({label: `Show the hidden ${q.label}`, run: () => editPiece(q, {hidden: false})}))] : []),
  ]);
}

function radarMenu(x, y) {
  const p = scan.pose();
  openMenu(x, y, "Radar", [
    {label: p.mirror ? "Left and right are swapped: swap back" : "Swap left and right", run: () => scan.setPose({...p, mirror: !p.mirror})},
    {label: "Turn it 90° left", run: () => scan.setPose({...p, yaw_deg: ((p.yaw_deg - 90 + 540) % 360) - 180})},
    {label: "Turn it 90° right", run: () => scan.setPose({...p, yaw_deg: ((p.yaw_deg + 90 + 540) % 360) - 180})},
    "-",
    {label: "Save this pose", disabled: !poseDirty(), run: savePose},
    {label: "Back to the saved pose", disabled: !poseDirty(), run: () => scan.setPose({...S.savedPose}, false)},
  ]);
}

function onMenu3d(ev) {
  ev.preventDefault();
  const h = hit3d(ev); if (!h) return;
  if (h.part.kind === "furniture") pieceMenu(ev.clientX, ev.clientY, scan.plan().parts[h.index]);
  else floorMenu(ev.clientX, ev.clientY, h.point.x, h.point.y);
}

async function savePose() {
  await deps.api("/api/scene/pose", {method: "PUT", body: scan.pose()});
  S.savedPose = {...scan.pose()}; scan.setPose(scan.pose(), false);
  deps.toast("Pose saved."); refresh(true);
}

function setEdit(on) {
  S.edit = on; $("twinedit").classList.toggle("on", on); $("twinpose").hidden = !on; S.fixedKey = "";
  $("twinplan").style.cursor = on ? "grab" : "crosshair";
  drawPanel(); drawPlan();
}

// ---- the panel: now, activity, pose check ------------------------------------------------------

const pct = v => (100 * v).toFixed(0) + " %";
const dur = s => s >= 3600 ? (s / 3600).toFixed(1) + " h" : s >= 120 ? Math.round(s / 60) + " min" : Math.round(s) + " s";
const clock = t => new Date(t * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit"});

function drawNow() {
  const m = S.last, el = $("twinnow"); if (!el || !m) return;
  const bits = [];
  for (const t of m.tracks || []) if (!t.shadow) bits.push(`<span class="chip" style="border-color:${trackColor(t.id)}">#${t.id} moves ${esc(placeText(place(...scan.toPlan(t.x, t.y))))}</span>`);
  for (const t of m.targets || []) if (t.kind === "still" && !t.echo && !t.regular) {
    const rate = t.breath_per_min || t.echo_repeat_per_min;
    bits.push(`<span class="chip" style="border-color:${rate ? C.still : C.presence}">still ${esc(placeText(place(...scan.toPlan(t.x, t.y))))}${rate ? " · repeats " + Math.round(rate) + "/min" : ""}</span>`);
  }
  const html = bits.join(" ");
  if (el.dataset.html !== html) { el.dataset.html = html; el.innerHTML = html; }
}

function sentence(e) {
  if (e.kind === "occupied") return "Somebody is in view";
  if (e.kind === "vacant") return "Nobody in view";
  if (e.kind === "room") return `#${e.track} went from ${esc(e.came_from || "outside the plan")} to <b>${esc(e.room)}</b>`;
  if (e.kind === "path") return `#${e.track} walked ${e.length_m.toFixed(1)} m in ${dur(e.duration_s)}: ${esc(placeName(e.came_from))} → <b>${esc(placeName(e.to))}</b>`;
  if (e.kind === "stay_start") return `Still at <b>${esc(placeName(e.at))}</b>`;
  return `Left <b>${esc(placeName(e.at))}</b> after ${dur(e.duration_s)}${e.repeat_per_min ? ` · repeats ${Math.round(e.repeat_per_min)}/min` : ""}`;
}
const KIND_COLOR = {occupied: C.moving, vacant: "#98a2b3", room: C.presence, path: C.path, stay_start: C.still, stay_end: C.still};

function drawActivity() {
  const el = $("activitylist"); if (!el) return;
  el.innerHTML = S.events.length ? "<table>" + S.events.slice(0, 40).map(e =>
    `<tr><td class="num muted">${clock(e.t)}</td><td><i class="sw" style="background:${KIND_COLOR[e.kind]}"></i>${sentence(e)}</td></tr>`).join("") + "</table>"
    : `<div class="empty">Nothing yet. An entry comes when somebody walks, stops or leaves.</div>`;
  const s = S.summary, sum = $("activitysummary");
  if (!s || !sum) return;
  sum.innerHTML = !s.stays.length && !s.paths ? "" :
    `<div class="stats"><div><b>${s.paths}</b>walks, ${s.path_length_m} m</div><div><b>${dur(s.stays.reduce((a, q) => a + q.seconds, 0))}</b>still time in ${s.stays.reduce((a, q) => a + q.stays, 0)} stays</div></div>`
    + (s.stays.length ? "<table><tr><th>Place</th><th>Stays</th><th>Time</th></tr>" + s.stays.slice(0, 8).map(q => `<tr><td><b>${esc(q.place)}</b> <span class="muted">${esc(q.piece ? q.room || "" : "")}</span></td><td class="num">${q.stays}</td><td class="num">${dur(q.seconds)}</td></tr>`).join("") + "</table>" : "")
    + (s.moves.length ? "<table><tr><th>Walk</th><th>Times</th></tr>" + s.moves.slice(0, 6).map(q => `<tr><td>${esc(q.move)}</td><td class="num">${q.count}</td></tr>`).join("") + "</table>" : "");
}

async function loadActivity() {
  try {
    const a = await deps.api("/api/activity?limit=300&lines=true");
    S.events = a.events.map(e => e.kind === "path" ? {...e, line: undefined} : e);
    S.paths = a.events.filter(e => e.kind === "path" && e.line).slice(0, 150);
    S.summary = await deps.api("/api/activity/summary?hours=24"); S.summaryAt = Date.now();
  } catch { return; }
  drawActivity(); drawSlow(); S.fixedKey = ""; drawPlan();
}

function drawPanel() {
  if (!scan.structured()) return;
  const p = scan.pose();
  for (const i of document.querySelectorAll("#twinpose [data-pose]")) { if (i.type === "checkbox") i.checked = p[i.dataset.pose]; else if (document.activeElement !== i) i.value = p[i.dataset.pose]; }
  const dirty = poseDirty();
  $("twinsave").disabled = $("twinrevert").disabled = !dirty;
  $("twinposenote").textContent = `The radar is ${placeText(place(p.x, p.y))}.${dirty ? " Not saved." : ""}`;
  if (!$("twincheck").open) return;  // the numbers below cost a pass over every cell: only when somebody looks
  const u = floorUse();
  if (!u) { $("twinuse").innerHTML = `<div class="empty">Waiting for the room model…</div>`; return; }
  const w = u.walked, d = u.dwell, share = (o, k) => o.total ? o[k] / o.total : 0;
  $("twinuse").innerHTML = `<div class="stats">
      <div><b>${pct(share(w, "free"))}</b>walked cells on free floor</div><div><b>${pct(share(w, "furniture"))}</b>on furniture</div>
      <div><b>${pct(share(w, "outside"))}</b>outside the plan</div><div><b>${pct(1 - share(d, "outside"))}</b>still time inside the plan</div></div>
    <div class="bar"><span style="width:${100 * share(w, "free")}%;background:#0072B2"></span><span style="width:${100 * share(w, "furniture")}%;background:#E69F00"></span><span style="width:${100 * share(w, "outside")}%;background:#c8102e"></span></div>
    <p class="help">${S.room.walked.length} walked cells and ${S.room.dwell.length} still cells from ${dur(S.room.seconds)} of radar time. A body walks on free floor, so a pose with a higher first number fits better. The numbers follow the pose as you change it.</p>`;
  const f = S.fusion, plan = scan.plan();
  $("twinreflect").innerHTML = !f?.count ? "" :
    `<p class="help">Saved pose: ${f.surface} of ${f.count} steady reflectors have a plan surface at their distance that is turned to the radar. A pose with no relation to the room gives ${pct(f.chance_share)}.</p>`
    + "<table><tr><th>Distance</th><th>Sideways</th><th>Up</th><th>Plan surface there</th><th>By chance</th></tr>" + f.reflectors.map(q =>
      `<tr><td class="num">${q.range_m.toFixed(2)} m</td><td class="num">${q.az_deg}°</td><td class="num">${q.el_deg}°</td>
       <td><i class="sw" style="background:${C[q.match]}"></i>${q.part == null ? "none" : esc(plan.parts[q.part].label) + (q.match === "edge" ? " (edge only)" : "")}</td><td class="num">${pct(q.chance)}</td></tr>`).join("") + "</table>";
}

// ``fusion``: also ask the service for the reflector check. It costs the service about a second, so it runs
// when the check is opened and after a pose is saved, not on the timer.
async function refresh(fusion = false) {
  if (!S.on) return;
  try { S.room = await deps.api("/api/room"); } catch { return; }
  drawSlow(); drawPanel(); S.fixedKey = ""; drawPlan();
  if (Date.now() - S.summaryAt > 60000) { try { S.summary = await deps.api("/api/activity/summary?hours=24"); S.summaryAt = Date.now(); drawActivity(); } catch { /* next round */ } }
  if (!fusion || !$("twincheck").open) return;
  try { S.fusion = await deps.api("/api/scene/fusion"); } catch { S.fusion = null; }
  drawSlow(); drawPanel();
}

function show() {
  const ok = scan.structured();
  if (!scan.info()) return;  // the plan is still on its way
  $("twinempty").hidden = ok; $("twinbody").hidden = !ok;
  if (!ok) { $("twinempty").innerHTML = "No room plan is stored, so this view has no room to show. Store one on the service host: <code>radarscope scan plan.glb</code> (a file with named walls, floors and furniture, for example a Polycam room-plan export). The <a href=\"#/signals\">Signals</a> view works without it."; return; }
  if (!S.three) initThree();
  if (!S.savedPose) S.savedPose = {...scan.pose()};
  buildRoom(); resize3d();
  if (!S.raf) S.raf = requestAnimationFrame(animate);
  drawPanel(); drawPlan(); drawNow();
}

// ---- wiring ------------------------------------------------------------------------------------

export function initTwin(d) {
  deps = d;
  scan.onChange(what => {
    if (!S.on) return;
    if (what === "parts" || !S.three || S.built !== scan.info()?.version) { show(); drawSlow(); drawLive(); }
    else { applyPose(); drawSlow(); drawLive(); drawPanel(); S.fixedKey = ""; drawPlan(); }
  });
  $("twinlayers").onchange = ev => { const k = ev.target.dataset.layer; if (!k) return; S.layers[k] = ev.target.checked; drawSlow(); drawLive(); S.fixedKey = ""; drawPlan(); };
  $("twincam").onclick = ev => { const b = ev.target.closest("button"); if (!b || !S.three) return; for (const x of $("twincam").children) x.classList.toggle("on", x === b); setCamera(b.dataset.eye); };
  $("twinedit").onclick = () => setEdit(!S.edit);
  $("twincheck").ontoggle = () => { if ($("twincheck").open) refresh(true); };
  $("twinpose").oninput = ev => {
    const k = ev.target.dataset.pose; if (!k) return;
    const v = ev.target.type === "checkbox" ? ev.target.checked : parseFloat(ev.target.value);
    if (typeof v === "number" && !Number.isFinite(v)) return;
    scan.setPose({...scan.pose(), [k]: v});
  };
  $("twinsave").onclick = d.act(savePose);
  $("twinrevert").onclick = () => scan.setPose({...S.savedPose}, false);
  addEventListener("pointerdown", ev => { if (!ev.target.closest("#ctx")) closeMenu(); });
  addEventListener("keydown", ev => { if (ev.key === "Escape") { closeMenu(); if (S.drag) { S.drag = null; S.fixedKey = ""; drawPlan(); } } });
  addEventListener("scroll", closeMenu, true);

  // the plan: read a position; right-click for the menu; in edit mode drag the radar, its handle, or a piece
  const c = $("twinplan"), xy = ev => { const r = c.getBoundingClientRect(), V = S.planView; return V ? [(ev.clientX - r.left - V.ox) / V.k, (V.oy - (ev.clientY - r.top)) / V.k] : null; };
  // the piece under the mouse: one that stands on the floor before a wall cabinet above it, the lower one first
  const pieceAt = q => {
    let best = null;
    scan.plan().parts.forEach((p, i) => {
      if (!isPiece(p) || hullDistance(p.hull, q[0], q[1]) !== 0) return;
      const rank = (p.z[0] > 1.2 ? 10 : 0) + p.z[1];
      if (!best || rank < best.rank) best = {index: i, part: p, rank};
    });
    return best;
  };
  const onRadar = q => { const p = scan.pose(); return Math.hypot(q[0] - p.x, q[1] - p.y) * S.planView.k < 12; };
  c.oncontextmenu = ev => {
    ev.preventDefault();
    const q = xy(ev); if (!q) return;
    const piece = pieceAt(q);
    if (onRadar(q)) radarMenu(ev.clientX, ev.clientY); else if (piece) pieceMenu(ev.clientX, ev.clientY, piece.part); else floorMenu(ev.clientX, ev.clientY, q[0], q[1]);
  };
  c.onpointerdown = ev => {
    if (ev.button !== 0 || !S.edit) return;
    const q = xy(ev); if (!q) return;
    const p = scan.pose(), {b} = scan.axes(), piece = pieceAt(q);
    if (Math.hypot(q[0] - p.x - b[0] * 0.75, q[1] - p.y - b[1] * 0.75) * S.planView.k < 12) S.drag = {kind: "turn"};
    else if (onRadar(q)) S.drag = {kind: "radar"};
    else if (piece) S.drag = {kind: "piece", piece: piece.index, part: piece.part, from: q, dx: 0, dy: 0};
    if (S.drag) { c.setPointerCapture(ev.pointerId); c.style.cursor = "grabbing"; }
  };
  c.onpointermove = ev => {
    const q = xy(ev); if (!q) return;
    const p = scan.pose(), g = S.drag;
    if (g?.kind === "radar") scan.setPose({...p, x: +q[0].toFixed(2), y: +q[1].toFixed(2)});
    else if (g?.kind === "turn") scan.setPose({...p, yaw_deg: Math.round(Math.atan2(q[0] - p.x, q[1] - p.y) * 180 / Math.PI)});
    else if (g?.kind === "piece") {
      g.dx = +(q[0] - g.from[0]).toFixed(2); g.dy = +(q[1] - g.from[1]).toFixed(2);
      const mesh = S.three.parts[g.piece].mesh; mesh.position.set(g.dx, g.dy, 0); S.three.renderer.shadowMap.needsUpdate = true; S.dirty = true; drawPlan();
    } else {
      const piece = pieceAt(q); setHover(piece ? piece.index : null);
      const [rx, ry] = scan.toRadar(q[0], q[1]);
      $("twinxy").textContent = `${placeText(place(q[0], q[1]))} · ${Math.hypot(rx, ry).toFixed(2)} m from the radar, ${(Math.atan2(rx, ry) * 180 / Math.PI).toFixed(0)}°`;
    }
  };
  c.onpointerup = c.onpointercancel = d.act(async () => {
    const g = S.drag; S.drag = null; c.style.cursor = S.edit ? "grab" : "crosshair";
    if (g?.kind !== "piece") return;
    if (!g.dx && !g.dy) return;
    try { await editPiece(g.part, {dx: +(g.part.edit.dx + g.dx).toFixed(3), dy: +(g.part.edit.dy + g.dy).toFixed(3)}); }
    catch (e) { S.three.parts[g.piece]?.mesh.position.set(0, 0, 0); S.fixedKey = ""; S.dirty = true; drawPlan(); throw e; }
  });
  c.onpointerleave = () => setHover(null);
}

export function onRoute(view) {
  const on = view === "live";
  if (on === S.on) return;
  S.on = on;
  clearInterval(S.timer); S.timer = null;
  if (!on) return;
  show();
  if (scan.structured()) { refresh(); loadActivity(); S.timer = setInterval(() => refresh(), 8000); }
}

export function onScan() { if (S.on) { show(); if (scan.structured() && !S.timer) { refresh(); loadActivity(); S.timer = setInterval(() => refresh(), 8000); } } }

export function onHello(m) { S.hello = m; S.trail = []; S.last = null; if (S.three?.pool.points) applyPose(); }

export function onFrame(m) {
  S.last = m;
  S.trail.push(m.points); if (S.trail.length > 12) S.trail.shift();
  if (m.activity) {
    S.events.unshift(...m.activity.slice().reverse()); S.events.length = Math.min(S.events.length, 300);
    if (S.on) { drawActivity(); if (m.activity.some(e => e.kind === "path")) loadActivity(); }
  }
  if (!S.on || document.hidden || !scan.structured() || !S.three?.pool.points) return;
  drawLive(); drawPlan(); drawNow();
}
