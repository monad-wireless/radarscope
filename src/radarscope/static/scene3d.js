// radarscope: the 3D scan of the room as a plotly mesh, moved into the radar's frame by the pose.
// The mesh is fetched once. A pose change only recomputes vertex positions in the browser.

const S = {info: null, mesh: null, colors: null, faces: null, listeners: []};

export const present = () => !!(S.info?.present && S.mesh);
export const pose = () => S.info?.pose;
export const info = () => S.info;
export const onChange = fn => S.listeners.push(fn);
const changed = () => S.listeners.forEach(fn => fn());

export async function load() {
  S.info = await (await fetch("/api/scene")).json();
  if (S.info.present && (!S.mesh || S.mesh.version !== S.info.version)) {
    S.mesh = await (await fetch("/api/scene/mesh")).json();
    const c = S.mesh.c, n = c.length / 3;
    S.colors = new Array(n);
    for (let i = 0; i < n; i++) S.colors[i] = `rgb(${c[3 * i]},${c[3 * i + 1]},${c[3 * i + 2]})`;
  }
  changed();
}

export function setPose(p) { S.info.pose = p; changed(); }

// Vertices in the radar's frame: x sideways, y along the boresight, z up.
function transformed() {
  const p = S.info.pose, a = p.yaw_deg * Math.PI / 180, m = p.mirror ? -1 : 1;
  const sx = Math.cos(a) * m, sy = -Math.sin(a) * m, bx = Math.sin(a), by = Math.cos(a);
  const v = S.mesh.v, n = v.length / 3, x = new Float32Array(n), y = new Float32Array(n), z = new Float32Array(n);
  for (let i = 0; i < n; i++) {
    const dx = v[3 * i] / 1000 - p.x, dy = v[3 * i + 1] / 1000 - p.y;
    x[i] = dx * sx + dy * sy; y[i] = dx * bx + dy * by; z[i] = v[3 * i + 2] / 1000 - p.z;
  }
  return {x, y, z};
}

// ceiling: false drops the faces of the top quarter that lie flat, so the room can be seen from above.
// A point of the radar's frame in the scan's own frame (the inverse of the pose transform).
export function toScan(x, y, z) {
  const p = S.info.pose, a = p.yaw_deg * Math.PI / 180, m = p.mirror ? -1 : 1;
  return [p.x + x * Math.cos(a) * m + y * Math.sin(a), p.y - x * Math.sin(a) * m + y * Math.cos(a), p.z + z];
}

export function trace({ceiling = false, back = false, opacity = 1, pick = false} = {}) {
  const {x, y, z} = transformed(), f = S.mesh.f, I = [], J = [], K = [];
  const zCut = S.info.min[2] + 0.72 * (S.info.max[2] - S.info.min[2]) - S.info.pose.z;
  for (let t = 0; t < f.length; t += 3) {
    const a = f[t], b = f[t + 1], c = f[t + 2];
    if (!back && y[a] < 0.1 && y[b] < 0.1 && y[c] < 0.1) continue;  // what is behind the radar hides the room from the default camera
    if (!ceiling && z[a] > zCut && z[b] > zCut && z[c] > zCut) {
      const ux = x[b] - x[a], uy = y[b] - y[a], uz = z[b] - z[a], vx = x[c] - x[a], vy = y[c] - y[a], vz = z[c] - z[a];
      const nx = uy * vz - uz * vy, ny = uz * vx - ux * vz, nz = ux * vy - uy * vx;
      if (nz * nz > 0.5 * (nx * nx + ny * ny + nz * nz)) continue;
    }
    I.push(a); J.push(b); K.push(c);
  }
  // A scan carries its light in its colours. A modelled scene (flat colour per piece) needs shading to show shape.
  const lighting = S.info.shaded ? {ambient: 0.55, diffuse: 0.9, specular: 0.05, fresnel: 0, roughness: 0.9}
                                 : {ambient: 1, diffuse: 0, specular: 0, fresnel: 0, roughness: 1};
  return {type: "mesh3d", x, y, z, i: I, j: J, k: K, vertexcolor: S.colors, opacity, flatshading: !!S.info.shaded, showlegend: true, meta: "scan",
          lighting, lightposition: {x: -2000, y: -3000, z: 6000},
          hovertemplate: pick ? "%{x:.2f} m sideways, %{y:.2f} m away, %{z:.2f} m up<br>click to keep this point<extra></extra>" : undefined,
          hoverinfo: pick ? undefined : "skip",
          name: S.info.shaded ? "room model (walls, furniture)" : `room scan (${S.info.source})`};
}

export function bounds() {
  const {x, y, z} = transformed();
  const mm = a => { let lo = Infinity, hi = -Infinity; for (const v of a) { if (v < lo) lo = v; if (v > hi) hi = v; } return [lo - 0.1, hi + 0.1]; };
  return {x: mm(x), y: mm(y), z: mm(z)};
}
