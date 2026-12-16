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


def convert(path: Path, cell_m: float = 0.05) -> dict[str, np.ndarray]:
    """Read a scan file. Needs the optional packages trimesh and pillow (``uv sync --extra scan``)."""
    try:
        import trimesh
    except ImportError as e:  # pragma: no cover
        raise SystemExit("reading a scan needs trimesh and pillow: uv sync --extra scan") from e
    loaded = trimesh.load(path)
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
        if self.directory is None:
            return
        if self._mesh_path.exists():
            with np.load(self._mesh_path) as z:
                self.mesh = {k: z[k] for k in z.files}
            self.version = int(self._mesh_path.stat().st_mtime)
        if self._pose_path.exists():
            self.pose = Pose(**json.loads(self._pose_path.read_text()))

    @property
    def _mesh_path(self) -> Path:
        return self.directory / "scene.npz"  # type: ignore[operator]

    @property
    def _pose_path(self) -> Path:
        return self.directory / "scene-pose.json"  # type: ignore[operator]

    def store(self, mesh: dict[str, np.ndarray]) -> None:
        assert self.directory is not None
        self.directory.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(self._mesh_path, **mesh)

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
        """Vertices in millimetres (scan frame), faces, colours: flat integer lists."""
        if self._json is None and self.mesh is not None:
            m = self.mesh
            self._json = json.dumps({"version": self.version, "v": np.round(m["vertices"] * 1000).astype(int).ravel().tolist(),
                                     "f": m["faces"].ravel().tolist(), "c": m["colors"].ravel().tolist()}, separators=(",", ":"))
        return self._json or "{}"
