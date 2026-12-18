// radarscope: the stored room plan and the radar's pose in it, as the app holds them.
// The mesh and the plan are fetched once per version. A pose change is local until it is saved.

const S = {info: null, mesh: null, plan: null, listeners: []};

export const present = () => !!(S.info?.present && S.mesh);
// A room plan: the scan has named parts (walls, floors, furniture) and a floor plan.
export const structured = () => present() && !!S.info.structured && !!S.plan;
export const info = () => S.info;
export const mesh = () => S.mesh;
export const plan = () => S.plan;
export const pose = () => S.info?.pose;
export const onChange = fn => S.listeners.push(fn);
const changed = what => S.listeners.forEach(fn => fn(what));

export async function load() {
  const pose = S.info?.pose;
  S.info = await (await fetch("/api/scene")).json();
  const fresh = S.info.present && (!S.mesh || S.mesh.version !== S.info.version);
  if (fresh) {
    S.mesh = await (await fetch("/api/scene/mesh")).json();
    S.plan = S.info.structured ? await (await fetch("/api/scene/plan")).json() : null;
  }
  if (pose && S.keepPose) S.info.pose = pose;  // an unsaved pose survives a reload of the parts
  changed(fresh ? "parts" : "pose");
}

// keep: the pose is not saved yet, so a reload of the parts must not replace it
export function setPose(p, keep = true) { S.info.pose = p; S.keepPose = keep; changed("pose"); }

// Sideways axis and boresight of the radar on the plan's floor.
export function axes() {
  const p = S.info.pose, a = p.yaw_deg * Math.PI / 180, m = p.mirror ? -1 : 1;
  return {s: [Math.cos(a) * m, -Math.sin(a) * m], b: [Math.sin(a), Math.cos(a)]};
}
// A floor point of the radar's frame, in the plan's frame, and back.
export function toPlan(x, y) { const p = S.info.pose, {s, b} = axes(); return [p.x + x * s[0] + y * b[0], p.y + x * s[1] + y * b[1]]; }
export function toRadar(px, py) { const p = S.info.pose, {s, b} = axes(), dx = px - p.x, dy = py - p.y; return [dx * s[0] + dy * s[1], dx * b[0] + dy * b[1]]; }
// A point of a radar that a rotor turned by turnDeg (counter-clockwise from above), in the frame of the radar at 0 deg,
// which is the frame the stored pose describes. A mirrored frame sees the same physical turn the other way round.
export function turnLocal(turnDeg) { return (S.info.pose.mirror ? -1 : 1) * (turnDeg || 0) * Math.PI / 180; }
export function turnXY(x, y, turnDeg) {
  const a = turnLocal(turnDeg); if (!a) return [x, y];
  return [x * Math.cos(a) - y * Math.sin(a), x * Math.sin(a) + y * Math.cos(a)];
}
