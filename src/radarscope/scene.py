"""A 3D scan of the room as the background of the radar's scene, and the radar's pose in it.

    radarscope scan room.glb        convert a scan (GLB, OBJ, PLY) and keep it in <recording dir>/_state

The scan is stored in its own frame, in metres, Z up (a glTF file is Y up and is turned). The
pose says where the radar is in that frame:

    x, y, z    position of the radar
    yaw_deg    direction of the radar's boresight on the floor plane, from the scan's +Y axis,
               positive toward +X
    mirror     True when the radar's +x axis points to the left of its boresight

A scan point p is shown at q = (d . s, d . b, d_z) with d = p - position, b the boresight and
s the sideways axis. The app does that transform, so a pose change needs no new mesh.

``fit_pose`` searches the pose that explains the radar's steady reflectors best. A smooth
surface returns a 60 GHz wave only where the wave meets it at about a right angle, so a
reflector counts as explained when the scan has a surface at its range (sharp, 4.4 cm bins),
inside its direction cell (coarse) and turned toward the radar.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np


@dataclass
class Pose:
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0
    yaw_deg: float = 0.0
    mirror: bool = False

    def axes(self) -> tuple[np.ndarray, np.ndarray]:
        """Sideways axis and boresight of the radar on the scan's floor plane."""
        a = np.radians(self.yaw_deg)
        s = np.array([np.cos(a), -np.sin(a)]) * (-1.0 if self.mirror else 1.0)
        return s, np.array([np.sin(a), np.cos(a)])

    def to_radar(self, p: np.ndarray) -> np.ndarray:
        s, b = self.axes()
        d = p - np.array([self.x, self.y, self.z])
        return np.column_stack([d[:, :2] @ s, d[:, :2] @ b, d[:, 2]])


def decimate(v: np.ndarray, f: np.ndarray, c: np.ndarray, cell_m: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Vertex clustering: every vertex in one cube of ``cell_m`` becomes one vertex (mean place, mean colour)."""
    key = np.floor(v / cell_m).astype(np.int64)
    _, inv, count = np.unique(key, axis=0, return_inverse=True, return_counts=True)
    inv = inv.ravel()
    nv = np.zeros((len(count), 3))
    nc = np.zeros((len(count), 3))
    np.add.at(nv, inv, v)
    np.add.at(nc, inv, c)
    nf = inv[f]
    nf = nf[(nf[:, 0] != nf[:, 1]) & (nf[:, 1] != nf[:, 2]) & (nf[:, 0] != nf[:, 2])]
    nf = nf[np.unique(np.sort(nf, axis=1), axis=0, return_index=True)[1]]
    return (nv / count[:, None]).astype(np.float32), nf.astype(np.int32), np.round(nc / count[:, None]).astype(np.uint8)


def vertex_normals(v: np.ndarray, f: np.ndarray) -> np.ndarray:
    fn = np.cross(v[f[:, 1]] - v[f[:, 0]], v[f[:, 2]] - v[f[:, 0]])  # length = 2 x area: an area weight
    n = np.zeros_like(v, dtype=np.float64)
    for k in range(3):
        np.add.at(n, f[:, k], fn)
    return (n / np.maximum(np.linalg.norm(n, axis=1, keepdims=True), 1e-12)).astype(np.float32)


# -- a room plan: a scan file whose objects have names (walls, floors, furniture) --------------

PART_KINDS = ("wall", "door", "floor", "ceiling", "furniture")
# First words of a furniture object's name -> (category, the word a person reads). Longest match first.
FURNITURE = (("storage_cabinet", "cabinet", "cabinet"), ("table_dining", "table", "dining table"), ("table", "table", "table"),
             ("chair_dining", "chair", "dining chair"), ("chair", "chair", "chair"), ("sofa", "sofa", "sofa"),
             ("television", "television", "television"), ("stove", "appliance", "stove"), ("oven", "appliance", "oven"),
             ("bed", "bed", "bed"), ("refrigerator", "appliance", "refrigerator"), ("sink", "appliance", "sink"),
             ("washer", "appliance", "washer"), ("toilet", "appliance", "toilet"), ("bathtub", "appliance", "bathtub"),
             ("fireplace", "appliance", "fireplace"), ("stairs", "stairs", "stairs"))
PART_RGB = {"wall": (236, 233, 226), "door": (150, 134, 112), "floor": (208, 188, 160), "ceiling": (245, 245, 242),
            "cabinet": (226, 222, 212), "table": (186, 150, 108), "chair": (120, 132, 150), "sofa": (98, 116, 142),
            "television": (36, 38, 44), "appliance": (72, 76, 88), "bed": (160, 150, 170), "stairs": (170, 160, 150),
            "furniture": (170, 165, 155)}
ROOM_PREFIX = {"Wall_": "wall", "Joint_": "wall", "Door_": "door", "Window_": "door", "Floor_": "floor", "Ceiling_": "ceiling"}


def describe_part(name: str) -> dict:
    """Kind, category and readable label of one named object of a room plan (the names a RoomPlan export gives)."""
    for prefix, kind in ROOM_PREFIX.items():
        if name.startswith(prefix):
            rest = name[len(prefix):]
            if kind in ("floor", "ceiling"):
                room = rest.replace("_", " ")  # a ceiling in pieces has a piece number at the end: convert_parts removes it
                return {"kind": kind, "category": kind, "label": f"{kind} of {room}", "room": room}
            what = "joint of two walls" if prefix == "Joint_" else "window" if prefix == "Window_" else kind
            return {"kind": kind, "category": kind, "label": f"{what} {rest}", "room": None}
    low = name.lower()
    for prefix, category, label in FURNITURE:
        if low.startswith(prefix):
            return {"kind": "furniture", "category": category, "label": label, "room": None}
    return {"kind": "furniture", "category": "furniture", "label": low.rsplit("_", 1)[0].replace("_", " "), "room": None}


def _in_triangles(tris: np.ndarray, x: float, y: float) -> bool:
    """True when the floor point lies in one of the triangles (n, 3, 2)."""
    if not len(tris):
        return False
    a, b, c = tris[:, 0], tris[:, 1], tris[:, 2]
    p = np.array([x, y])
    d1 = (b[:, 0] - a[:, 0]) * (p[1] - a[:, 1]) - (b[:, 1] - a[:, 1]) * (p[0] - a[:, 0])
    d2 = (c[:, 0] - b[:, 0]) * (p[1] - b[:, 1]) - (c[:, 1] - b[:, 1]) * (p[0] - b[:, 0])
    d3 = (a[:, 0] - c[:, 0]) * (p[1] - c[:, 1]) - (a[:, 1] - c[:, 1]) * (p[0] - c[:, 0])
    return bool((((d1 >= 0) & (d2 >= 0) & (d3 >= 0)) | ((d1 <= 0) & (d2 <= 0) & (d3 <= 0))).any())


def hull2d(p: np.ndarray) -> np.ndarray:
    """Convex hull of floor points, counter-clockwise (monotone chain)."""
    p = np.unique(np.round(p, 3), axis=0)
    if len(p) < 3:
        return p
    p = p[np.lexsort((p[:, 1], p[:, 0]))]

    def half(points: np.ndarray) -> list:
        out: list = []
        for q in points:
            while len(out) >= 2 and (out[-1][0] - out[-2][0]) * (q[1] - out[-2][1]) - (out[-1][1] - out[-2][1]) * (q[0] - out[-2][0]) <= 0:
                out.pop()
            out.append(q)
        return out

    lower, upper = half(p), half(p[::-1])
    return np.array(lower[:-1] + upper[:-1])


def convert_parts(loaded, source: str, y_up: bool) -> dict[str, np.ndarray]:
    """The named objects of a loaded scan file (a trimesh scene), each at its place in the file's frame."""
    objects = {}
    for n in loaded.graph.nodes_geometry:
        T, gname = loaded.graph[n]
        g = loaded.geometry[gname]
        objects[str(n)] = (np.asarray(g.vertices, np.float64) @ T[:3, :3].T + T[:3, 3], np.asarray(g.faces, np.int64))
    return build_parts(objects, source, y_up)


def build_parts(objects: dict[str, tuple[np.ndarray, np.ndarray]], source: str, y_up: bool = False) -> dict[str, np.ndarray]:
    """A room plan from named objects (name -> vertices, faces). Every object stays one part: nothing is merged or thinned."""
    V, F, C, P, parts = [], [], [], [], []
    off = 0
    nodes = sorted(objects)
    world = {n: objects[n][0] for n in nodes}
    # A floor is thin along the up axis. That is safer than the file type: an OBJ of a room plan is Y up too.
    floors_in = [n for n in nodes if n.startswith("Floor_")]
    y_up = bool(np.argmin(np.mean([np.ptp(world[n], axis=0) for n in floors_in], axis=0)) == 1) if floors_in else y_up
    floor_rooms = {describe_part(n)["room"] for n in nodes if n.startswith("Floor_")}
    for node in nodes:
        v = world[node]
        if y_up:
            v = np.column_stack([v[:, 0], -v[:, 2], v[:, 1]])
        f = objects[node][1]
        if not len(f):
            continue
        d = describe_part(node)
        if d["kind"] == "ceiling" and d["room"] not in floor_rooms and d["room"].rsplit(" ", 1)[0] in floor_rooms:
            d["room"] = d["room"].rsplit(" ", 1)[0]
            d["label"] = f"ceiling of {d['room']}"
        rgb = PART_RGB.get(d["category"], PART_RGB["furniture"])
        parts.append({"name": node, **d, "color": list(rgb), "faces": [sum(len(a) for a in F), len(f)], "vertices": [off, len(v)],
                      "min": np.round(v.min(axis=0), 3).tolist(), "max": np.round(v.max(axis=0), 3).tolist()})
        V.append(v); F.append(f + off); C.append(np.tile(np.array(rgb, np.uint8), (len(v), 1)))
        P.append(np.full(len(f), len(parts) - 1, np.int16))
        off += len(v)
    v, f, part = np.concatenate(V).astype(np.float32), np.concatenate(F).astype(np.int32), np.concatenate(P)
    mesh = {"vertices": v, "faces": f, "colors": np.concatenate(C), "normals": vertex_normals(v, f), "face_part": part}
    # the room of each piece: the floor under its centre
    floors = {p["room"]: floor_triangles(mesh, i) for i, p in enumerate(parts) if p["kind"] == "floor"}
    rooms = []
    for name, tris in floors.items():
        e1, e2 = tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0]
        ceil = [p for p in parts if p["kind"] == "ceiling" and p["room"] == name]
        fz = max(p["max"][2] for p in parts if p["kind"] == "floor" and p["room"] == name)
        rooms.append({"name": name, "area_m2": round(float(np.abs(e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0]).sum() / 2), 2), "floor_z": fz,
                      "ceiling_z": [min(p["min"][2] for p in ceil), max(p["max"][2] for p in ceil)] if ceil else None})
    for p in parts:
        if p["room"] is None:
            cx, cy = (p["min"][0] + p["max"][0]) / 2, (p["min"][1] + p["max"][1]) / 2
            p["room"] = next((name for name, tris in floors.items() if _in_triangles(tris, cx, cy)), None)
    mesh["meta"] = np.array(json.dumps({"source": source, "cell_m": 0.0, "shaded": True, "structured": True, "source_vertices": len(v),
                                        "source_faces": len(f), "parts": parts, "rooms": rooms}))
    return mesh


def floor_triangles(mesh: dict[str, np.ndarray], part: int) -> np.ndarray:
    """The faces of one part that look up, on the floor plane: (n, 3, 2)."""
    v, f = mesh["vertices"].astype(np.float64), mesh["faces"][mesh["face_part"] == part]
    t = v[f]
    n = np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0])
    up = n[:, 2] > 0.5 * np.linalg.norm(n, axis=1)
    return t[up][:, :, :2]


def wall_openings(tri: np.ndarray, step_m: float = 0.02) -> list[dict]:
    """Doorways and windows of one wall, from its faces (n, 3, 3).

    The wall's side faces have a hole where an opening is. The wall is probed along its length at two
    heights above its foot: open at 0.5 m is a doorway, open only at 1.5 m is a window.
    """
    pts = tri.reshape(-1, 3)
    c = pts[:, :2].mean(axis=0)
    _, _, vt = np.linalg.svd(pts[:, :2] - c, full_matrices=False)
    along = vt[0]
    n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    nn = np.maximum(np.linalg.norm(n, axis=1), 1e-12)
    side = (np.abs(n[:, 2]) < 0.3 * nn) & (np.abs(n[:, :2] @ along) < 0.3 * nn)
    t = tri[side]
    if not len(t):
        return []
    a = (t[:, :, :2] - c) @ along  # (n, 3): place along the wall
    z = t[:, :, 2]
    lo, hi, z0 = float(a.min()), float(a.max()), float(pts[:, 2].min())
    probe = np.arange(lo + step_m, hi - step_m + 1e-9, step_m)

    def covered(height: float) -> np.ndarray:
        px, pz = probe[:, None], z0 + height
        d1 = (a[:, 1] - a[:, 0]) * (pz - z[:, 0]) - (z[:, 1] - z[:, 0]) * (px - a[:, 0])
        d2 = (a[:, 2] - a[:, 1]) * (pz - z[:, 1]) - (z[:, 2] - z[:, 1]) * (px - a[:, 1])
        d3 = (a[:, 0] - a[:, 2]) * (pz - z[:, 2]) - (z[:, 0] - z[:, 2]) * (px - a[:, 2])
        return (((d1 >= 0) & (d2 >= 0) & (d3 >= 0)) | ((d1 <= 0) & (d2 <= 0) & (d3 <= 0))).any(axis=1)

    low, high = covered(0.5), covered(1.5)
    out = []
    for kind, open_ in (("doorway", ~low), ("window", low & ~high)):
        edge = np.flatnonzero(np.diff(np.concatenate([[False], open_, [False]]).astype(int)))
        for i0, i1 in zip(edge[::2], edge[1::2], strict=True):
            if (i1 - i0) * step_m < 0.3:
                continue
            p0, p1 = c + along * (probe[i0] - step_m / 2), c + along * (probe[i1 - 1] + step_m / 2)
            out.append({"kind": kind, "width_m": round(float(np.linalg.norm(p1 - p0)), 2),
                        "from": np.round(p0, 3).tolist(), "to": np.round(p1, 3).tolist()})
    return out


def surface_samples(mesh: dict[str, np.ndarray], spacing_m: float = 0.04, seed: int = 0) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Points spread over every face (about one per ``spacing_m`` squared), with the face normal and the part of each."""
    v, f = mesh["vertices"].astype(np.float64), mesh["faces"]
    a, b, c = v[f[:, 0]], v[f[:, 1]], v[f[:, 2]]
    cr = np.cross(b - a, c - a)
    area2 = np.linalg.norm(cr, axis=1)
    ok = area2 > 1e-9
    k = np.where(ok, np.maximum(1, np.ceil(area2 / 2 / spacing_m**2)), 0).astype(int)
    idx = np.repeat(np.arange(len(f)), k)
    u = np.random.default_rng(seed).random((len(idx), 2))
    flip = u.sum(axis=1) > 1
    u[flip] = 1 - u[flip]
    p = a[idx] + u[:, :1] * (b - a)[idx] + u[:, 1:] * (c - a)[idx]
    part = mesh["face_part"][idx] if "face_part" in mesh else np.zeros(len(idx), np.int16)
    return p, cr[idx] / area2[idx, None], part


def explain(points: np.ndarray, normals: np.ndarray, part: np.ndarray, reflectors: list[dict], pose: Pose, *, r_max_m: float = 6.0,
            range_tol_m: float = 0.07, az_tol: float = 10.0, el_tol: float = 35.0, facing_deg: float = 25.0) -> dict:
    """Which surface of the room plan can be each steady reflector, at one pose.

    For each reflector, the surface points inside its direction cell and at its range (see the module text):

      surface   one of them is turned toward the radar (within ``facing_deg``): a mirror-like return fits
      edge      a surface is there, but turned away: only an edge or a corner of it can return
      none      the plan has nothing at that range in that cell

    ``chance`` of a reflector is the share of the range axis in its cell that would count as "surface". The
    mean chance is what a pose with no relation to the room scores, so compare the surface share with it.
    Nothing checks if another object hides the surface from the radar.
    """
    d = points - np.array([pose.x, pose.y, pose.z])
    r = np.linalg.norm(d, axis=1)
    keep = (r > 0.3) & (r < r_max_m)
    d, r, pts, nrm, prt = d[keep], r[keep], points[keep], normals[keep], part[keep]
    facing = np.abs(np.einsum("ij,ij->i", nrm, d)) / r
    q = pose.to_radar(pts)
    az, el = np.degrees(np.arctan2(q[:, 0], q[:, 1])), np.degrees(np.arcsin(np.clip(q[:, 2] / r, -1, 1)))
    turned = facing >= np.cos(np.radians(facing_deg))
    edges = np.arange(0.3, r_max_m + 1e-9, 0.02)
    rows = []
    for ref in reflectors:
        cell = (np.abs(az - ref["az_deg"]) <= az_tol) & (np.abs(el - ref["el_deg"]) <= el_tol)
        near = cell & (np.abs(r - ref["range_m"]) <= range_tol_m)
        covered = np.zeros(len(edges), bool)
        for rr in r[cell & turned]:
            covered[np.searchsorted(edges, rr - range_tol_m):np.searchsorted(edges, rr + range_tol_m)] = True
        row = {"range_m": ref["range_m"], "az_deg": ref["az_deg"], "el_deg": ref["el_deg"], "match": "none", "part": None,
               "chance": round(float(covered.mean()), 3)}
        pick = near & turned
        if pick.any():
            row["match"] = "surface"
            j = np.flatnonzero(pick)[np.argmax(facing[pick])]
        elif near.any():
            row["match"] = "edge"
            j = np.flatnonzero(near)[np.argmin(np.abs(r[near] - ref["range_m"]))]
        else:
            j = None
        if j is not None:
            row.update(part=int(prt[j]), point=np.round(pts[j], 3).tolist(), range_gap_m=round(float(r[j] - ref["range_m"]), 3),
                       incidence_deg=round(float(np.degrees(np.arccos(min(1.0, facing[j])))), 1))
        rows.append(row)
    n = max(len(rows), 1)
    return {"reflectors": rows, "count": len(rows), "surface": sum(q["match"] == "surface" for q in rows),
            "edge": sum(q["match"] == "edge" for q in rows), "none": sum(q["match"] == "none" for q in rows),
            "surface_share": round(sum(q["match"] == "surface" for q in rows) / n, 3),
            "chance_share": round(sum(q["chance"] for q in rows) / n, 3),
            "tolerances": {"range_m": range_tol_m, "az_deg": az_tol, "el_deg": el_tol, "facing_deg": facing_deg}}


def floor_use(plan: dict, pose: Pose, walked: list, dwell: list) -> dict:
    """Where the radar's walked cells and dwell cells fall on the plan, at one pose.

    A cell counts as ``free`` on a floor and off every piece of furniture, ``furniture`` on a piece, and
    ``outside`` off every floor. Walked cells weigh by their detections, dwell cells by their seconds.
    A reflection off a wall puts a body outside the room, so ``outside`` is never zero.
    """
    s, b = pose.axes()
    rooms = [(r["name"], np.array(r["triangles"], float).reshape(-1, 3, 2)) for r in plan["rooms"]]
    hulls = [(i, np.array(p["hull"], float)) for i, p in enumerate(plan["parts"])
             if p["kind"] == "furniture" and len(p["hull"]) >= 3 and not p.get("hidden")]

    def inside(h: np.ndarray, x: float, y: float) -> bool:
        e = np.roll(h, -1, axis=0) - h
        return bool(((e[:, 0] * (y - h[:, 1]) - e[:, 1] * (x - h[:, 0])) >= -1e-9).all())

    def tally(cells: list, weight_at: int) -> dict:
        out = {"free": 0.0, "furniture": 0.0, "outside": 0.0}
        by_room: dict[str, float] = {}
        by_part: dict[int, float] = {}
        for c in cells:
            x, y = pose.x + c[0] * s[0] + c[1] * b[0], pose.y + c[0] * s[1] + c[1] * b[1]
            w = float(c[weight_at])
            room = next((n for n, t in rooms if _in_triangles(t, x, y)), None)
            piece = next((i for i, h in hulls if inside(h, x, y)), None)
            out["outside" if room is None else "furniture" if piece is not None else "free"] += w
            if room is not None:
                by_room[room] = by_room.get(room, 0.0) + w
                if piece is not None:
                    by_part[piece] = by_part.get(piece, 0.0) + w
        total = max(sum(out.values()), 1e-9)
        return {"cells": len(cells), "total": round(total, 1), **{k: round(v / total, 3) for k, v in out.items()},
                "by_room": {k: round(v / total, 3) for k, v in by_room.items()},
                "by_part": {str(k): round(v / total, 3) for k, v in by_part.items()}}

    return {"walked": tally(walked, 3), "dwell": tally(dwell, 2)}


def convert(path: Path, cell_m: float = 0.05) -> dict[str, np.ndarray]:
    """Read a scan file. Needs the optional packages trimesh and pillow (``uv sync --extra scan``).

    A file whose objects have room-plan names (``Wall_0``, ``Floor_Kitchen``, ``sofa_rect_0``) keeps every
    object as a part. Any other file is one photographic mesh, thinned to ``cell_m``.
    """
    try:
        import trimesh
    except ImportError as e:  # pragma: no cover
        raise SystemExit("reading a scan needs trimesh and pillow: uv sync --extra scan") from e
    y_up = path.suffix.lower() in (".glb", ".gltf")
    loaded = trimesh.load(path, **({} if y_up else {"split_object": True, "group_material": False}))
    names = [str(n) for n in loaded.graph.nodes_geometry] if isinstance(loaded, trimesh.Scene) else []
    if sum(n.startswith(tuple(ROOM_PREFIX)) for n in names) >= 3:
        return convert_parts(loaded, path.name, y_up)
    mesh = loaded.to_geometry() if hasattr(loaded, "to_geometry") else loaded
    v = np.asarray(mesh.vertices, np.float64)
    c = np.asarray(mesh.visual.to_color().vertex_colors)[:, :3].astype(np.float64)
    if path.suffix.lower() in (".glb", ".gltf"):
        v = np.column_stack([v[:, 0], -v[:, 2], v[:, 1]])  # glTF is Y up: turn it to Z up, still right-handed
    v, f, c = decimate(v, np.asarray(mesh.faces), c, cell_m)
    return {"vertices": v, "faces": f, "colors": c, "normals": vertex_normals(v, f),
            "meta": np.array(json.dumps({"source": path.name, "cell_m": cell_m, "source_vertices": len(mesh.vertices),
                                         "source_faces": len(mesh.faces)}))}


def fit_pose(vertices: np.ndarray, normals: np.ndarray, reflectors: list[dict], start: Pose, *,
             span_m: tuple[float, float, float] = (0.6, 0.4, 0.6), step_m: float = 0.1, yaw_span: float = 24.0, yaw_step: float = 3.0,
             range_tol_m: float = 0.07, az_tol: float = 10.0, el_tol: float = 35.0, facing_deg: float = 25.0) -> dict:
    """Grid search around ``start``. Returns the best pose, its score and the scores of all poses.

    Score of a pose: the share of the reflectors that the scan explains (see the module text).
    """
    rr = np.array([r["range_m"] for r in reflectors])
    ra = np.array([r["az_deg"] for r in reflectors])
    re = np.array([r["el_deg"] for r in reflectors])
    cos_min = np.cos(np.radians(facing_deg))
    yaws = np.arange(-yaw_span, yaw_span + 1e-9, yaw_step) + start.yaw_deg
    grid = [np.arange(-s, s + 1e-9, step_m) for s in span_m]
    rows = []
    for dx in grid[0]:
        for dy in grid[1]:
            for dz in grid[2]:
                t = np.array([start.x + dx, start.y + dy, start.z + dz])
                d = vertices - t
                r = np.linalg.norm(d, axis=1)
                facing = np.abs(np.einsum("ij,ij->i", normals, d)) / np.maximum(r, 1e-9)
                ok = (r > 0.5) & (r < rr.max() + 0.2) & (facing >= cos_min)
                d, r = d[ok], r[ok]
                near_r = np.abs(r[:, None] - rr[None, :]) <= range_tol_m
                near_e = np.abs(np.degrees(np.arcsin(d[:, 2] / r))[:, None] - re[None, :]) <= el_tol
                near = near_r & near_e
                phi = np.degrees(np.arctan2(d[:, 0], d[:, 1]))  # direction on the floor plane, from +Y toward +X
                for yaw in yaws:
                    az = (phi - yaw + 180.0) % 360.0 - 180.0
                    for mirror in (False, True):
                        a = -az if mirror else az
                        hit = (near & (np.abs(a[:, None] - ra[None, :]) <= az_tol)).any(axis=0)
                        rows.append((float(hit.mean()), t[0], t[1], t[2], float(yaw), mirror))
    score = np.array([q[0] for q in rows])
    best = rows[int(np.argmax(score))]
    by_mirror = {m: float(max(q[0] for q in rows if q[5] is m)) for m in (False, True)}
    return {"pose": Pose(round(best[1], 3), round(best[2], 3), round(best[3], 3), round(best[4], 1), best[5]),
            "score": best[0], "reflectors": len(reflectors), "poses": len(rows),
            "score_median": float(np.median(score)), "score_p99": float(np.percentile(score, 99)),
            "best_by_mirror": by_mirror, "rows": rows}


@dataclass
class Scene:
    """The stored scan and pose of one service. ``directory`` None: no scan is kept."""

    directory: Path | None

    def __post_init__(self) -> None:
        self.mesh: dict[str, np.ndarray] | None = None
        self.pose = Pose()
        self.version = 0
        self._json: str | None = None
        self._plan: dict | None = None
        self._samples: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None
        self._lookup: tuple | None = None
        if self.directory is None:
            return
        self.raw: dict[str, np.ndarray] | None = None  # the scan as stored; ``mesh`` is the scan with the edits applied
        self.edits: dict = {"revision": 0, "parts": {}}
        if self._mesh_path.exists():
            with np.load(self._mesh_path) as z:
                self.raw = {k: z[k] for k in z.files}
            if self._edits_path.exists():
                self.edits = json.loads(self._edits_path.read_text())
            self._apply_edits()
        if self._pose_path.exists():
            self.pose = Pose(**json.loads(self._pose_path.read_text()))

    @property
    def _mesh_path(self) -> Path:
        return self.directory / "scene.npz"  # type: ignore[operator]

    @property
    def _edits_path(self) -> Path:
        return self.directory / "scene-edits.json"  # type: ignore[operator]

    # -- edits a person makes to the parts of a room plan: the stored scan is never changed ------

    def _apply_edits(self) -> None:
        raw = self.raw
        assert raw is not None
        self._json = self._plan = self._samples = None
        self.version = int(self._mesh_path.stat().st_mtime) * 1000 + int(self.edits["revision"]) % 1000
        if "face_part" not in raw or not self.edits["parts"]:
            self.mesh = raw
            return
        meta = json.loads(str(raw["meta"]))
        v, c = raw["vertices"].astype(np.float64), raw["colors"].copy()
        floors = {p["room"]: floor_triangles(raw, i) for i, p in enumerate(meta["parts"]) if p["kind"] == "floor"}
        for p in meta["parts"]:
            e = self.edits["parts"].get(p["name"])
            if not e:
                continue
            v0, n = p["vertices"]
            pts = v[v0:v0 + n]
            centre = (pts[:, :2].min(axis=0) + pts[:, :2].max(axis=0)) / 2
            a = np.radians(e.get("yaw_deg", 0.0))
            rot = np.array([[np.cos(a), -np.sin(a)], [np.sin(a), np.cos(a)]])
            pts[:, :2] = (pts[:, :2] - centre) @ rot.T + centre + [e.get("dx", 0.0), e.get("dy", 0.0)]
            p.update(min=np.round(pts.min(axis=0), 3).tolist(), max=np.round(pts.max(axis=0), 3).tolist(), edited=True,
                     edit={"dx": e.get("dx", 0.0), "dy": e.get("dy", 0.0), "yaw_deg": e.get("yaw_deg", 0.0)},
                     hidden=bool(e.get("hidden", False)), label=e.get("label") or p["label"], category=e.get("category") or p["category"])
            p["color"] = list(PART_RGB.get(p["category"], PART_RGB["furniture"]))
            c[v0:v0 + n] = p["color"]
            cx, cy = (p["min"][0] + p["max"][0]) / 2, (p["min"][1] + p["max"][1]) / 2
            p["room"] = next((name for name, tris in floors.items() if _in_triangles(tris, cx, cy)), None)
        vf = v.astype(np.float32)
        self.mesh = {**raw, "vertices": vf, "colors": c, "normals": vertex_normals(vf, raw["faces"]), "meta": np.array(json.dumps(meta))}

    def edit_part(self, name: str, changes: dict | None) -> dict:
        """Set the edits of one furniture part (``None``: remove them). Returns the part as it is now."""
        if not self.structured:
            raise KeyError(name)
        parts = json.loads(str(self.raw["meta"]))["parts"]  # type: ignore[index]
        if not any(p["name"] == name and p["kind"] == "furniture" for p in parts):
            raise KeyError(name)
        if changes is None:
            self.edits["parts"].pop(name, None)
        else:
            self.edits["parts"][name] = {**self.edits["parts"].get(name, {}), **changes}
        self.edits["revision"] = int(self.edits["revision"]) + 1
        if self.directory is not None:
            self._edits_path.write_text(json.dumps(self.edits, indent=1))
        self._apply_edits()
        return next(p for p in json.loads(str(self.mesh["meta"]))["parts"] if p["name"] == name)  # type: ignore[index]

    @property
    def _pose_path(self) -> Path:
        return self.directory / "scene-pose.json"  # type: ignore[operator]

    def store(self, mesh: dict[str, np.ndarray]) -> None:
        """Keep a new scan. The edits belonged to the parts of the old scan, so they are set aside."""
        assert self.directory is not None
        self.directory.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(self._mesh_path, **mesh)
        if self._edits_path.exists():
            self._edits_path.replace(self._edits_path.with_suffix(".old.json"))

    def set_pose(self, pose: Pose) -> None:
        self.pose = pose
        if self.directory is not None:
            self.directory.mkdir(parents=True, exist_ok=True)
            self._pose_path.write_text(json.dumps(asdict(pose)))

    def info(self) -> dict:
        if self.mesh is None:
            return {"present": False, "pose": asdict(self.pose)}
        v = self.mesh["vertices"]
        return {"present": True, "version": self.version, **json.loads(str(self.mesh["meta"])),
                "vertices": len(v), "faces": len(self.mesh["faces"]),
                "min": np.round(v.min(axis=0), 2).tolist(), "max": np.round(v.max(axis=0), 2).tolist(), "pose": asdict(self.pose)}

    def mesh_json(self) -> str:
        """Vertices in millimetres (scan frame), faces, colours: flat integer lists. A room plan adds the part of each face."""
        if self._json is None and self.mesh is not None:
            m = self.mesh
            body = {"version": self.version, "v": np.round(m["vertices"] * 1000).astype(int).ravel().tolist(),
                    "f": m["faces"].ravel().tolist(), "c": m["colors"].ravel().tolist()}
            if "face_part" in m:
                body["p"] = m["face_part"].tolist()
            self._json = json.dumps(body, separators=(",", ":"))
        return self._json or "{}"

    @property
    def structured(self) -> bool:
        return self.mesh is not None and "face_part" in self.mesh

    def plan(self) -> dict | None:
        """The floor plan of a room plan: each room's floor as triangles, each part's outline on the floor. Scan frame, metres."""
        if not self.structured:
            return None
        if self._plan is None:
            m = self.mesh
            meta = json.loads(str(m["meta"]))
            v = m["vertices"].astype(np.float64)
            parts = []
            for i, p in enumerate(meta["parts"]):
                f = m["faces"][m["face_part"] == i]
                row = {"name": p["name"], "kind": p["kind"], "category": p["category"], "label": p["label"], "room": p["room"],
                       "hidden": bool(p.get("hidden", False)), "edited": bool(p.get("edited", False)),
                       "edit": p.get("edit", {"dx": 0.0, "dy": 0.0, "yaw_deg": 0.0}),
                       "z": [p["min"][2], p["max"][2]], "hull": np.round(hull2d(v[np.unique(f)][:, :2]), 3).tolist()}
                if p["kind"] == "wall":
                    # where the wall stands on the floor: its level faces at its foot.
                    # The foot is whole under a doorway, so the openings are listed too.
                    t = v[f]
                    n = np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0])
                    foot = (np.abs(n[:, 2]) > 0.5 * np.linalg.norm(n, axis=1)) & (t[:, :, 2].max(axis=1) <= p["min"][2] + 0.02)
                    row["triangles"] = np.round(t[foot][:, :, :2], 3).reshape(-1, 6).tolist()
                    row["openings"] = wall_openings(t) if not p["name"].startswith("Joint_") else []
                parts.append(row)
            rooms = []
            for r in meta["rooms"]:
                tris = [floor_triangles(m, i) for i, p in enumerate(meta["parts"]) if p["kind"] == "floor" and p["room"] == r["name"]]
                rooms.append({**r, "triangles": np.round(np.concatenate(tris), 3).reshape(-1, 6).tolist()})
            self._plan = {"version": self.version, "source": meta["source"], "rooms": rooms, "parts": parts,
                          "min": np.round(v.min(axis=0), 3).tolist(), "max": np.round(v.max(axis=0), 3).tolist()}
        return self._plan

    def fusion(self, room: dict) -> dict | None:
        """The room model of the radar (``RoomModel.snapshot``) laid on the room plan at the stored pose."""
        plan = self.plan()
        if plan is None:
            return None
        if self._samples is None:
            pts, nrm, part = surface_samples(self.mesh)
            shown = ~np.isin(part, [i for i, p in enumerate(plan["parts"]) if p["hidden"]])
            self._samples = (pts[shown], nrm[shown], part[shown])
        return {"pose": asdict(self.pose), **explain(*self._samples, room.get("reflectors", []), self.pose),
                "floor": floor_use(plan, self.pose, room.get("walked", []), room.get("dwell", []))}

    def locate(self, x: float, y: float, reach_m: float = 0.45) -> dict:
        """Where a point of the radar's frame is on the room plan: its room, and the piece of furniture it is on or next to.

        Without a room plan every field is None. ``xy`` is the point in the plan's frame.
        """
        plan = self.plan()
        if plan is None:
            return {"room": None, "piece": None, "label": None, "on": False, "xy": None}
        if self._lookup is None or self._lookup[0] != self.version:
            self._lookup = (self.version, [(r["name"], np.array(r["triangles"], float).reshape(-1, 3, 2)) for r in plan["rooms"]],
                            [(p, np.array(p["hull"], float)) for p in plan["parts"]
                             if p["kind"] == "furniture" and not p["hidden"] and len(p["hull"]) >= 3 and p["z"][0] <= 1.2])
        s, b = self.pose.axes()
        px, py = self.pose.x + x * s[0] + y * b[0], self.pose.y + x * s[1] + y * b[1]
        room = next((n for n, t in self._lookup[1] if _in_triangles(t, px, py)), None)
        best, best_d = None, reach_m
        for p, h in self._lookup[2]:
            e = np.roll(h, -1, axis=0) - h
            w = np.array([px, py]) - h
            if ((e[:, 0] * w[:, 1] - e[:, 1] * w[:, 0]) >= 0).all():
                best, best_d = p, 0.0
                break
            t = np.clip((w * e).sum(axis=1) / np.maximum((e * e).sum(axis=1), 1e-12), 0, 1)
            d = float(np.linalg.norm(w - t[:, None] * e, axis=1).min())
            if d < best_d:
                best, best_d = p, d
        return {"room": room, "piece": best["name"] if best else None, "label": best["label"] if best else None,
                "on": best is not None and best_d == 0.0, "xy": [round(px, 2), round(py, 2)]}
